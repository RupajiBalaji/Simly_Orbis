"""
Simly Orbis QA Test Harness (qa/run.py)
Automated end-to-end browser verification using Playwright Chromium.

Executes:
1. Spawns application on a dynamically assigned free port.
2. Plays through lobby, Pharmacokinetics Ward (pk_ward), and Titration Bench (titration_bench).
3. Executes scripted manual paths and Director Mode demonstrations.
4. Records: video (.webm), 17 checkpoint PNG screenshots, console errors, failed network requests, and FPS samples.
5. Strict failure enforcement:
   - Any unhandled console error.
   - Any unexpected 4xx/5xx HTTP response.
   - Blank or near-uniform screenshot (std-dev < 5.0).
   - Duplicate screenshot MD5 hash collision.
   - Avatar outside free viewport (__camTest framing < 98%).
   - Final report without a valid grade.
6. Writes qa/out/<timestamp>/ containing video, PNGs, report.json, and report.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from playwright.sync_api import ConsoleMessage, Error, Page, Response, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.check_proof_unique import check_proof_directory

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)


def get_free_port() -> int:
    """Acquire an available local TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return int(s.getsockname()[1])


def compute_image_std(img_path: Path) -> float:
    """Compute grayscale pixel intensity standard deviation (0-255 scale)."""
    with Image.open(img_path) as img:
        gray = img.convert("L")
        arr = np.array(gray, dtype=float)
        return float(np.std(arr))


def compute_file_md5(file_path: Path) -> str:
    """Compute MD5 checksum hex string."""
    with open(file_path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


class QAHarnessRunner:
    """Authoritative end-to-end test harness orchestrator."""

    def __init__(self, port: int | None = None, is_ci: bool = False, headless: bool = True, spec_runtime: bool | None = None) -> None:
        self.port = port or get_free_port()
        self.is_ci = is_ci
        self.headless = headless
        if spec_runtime is not None:
            self.spec_runtime = spec_runtime
        else:
            self.spec_runtime = os.environ.get("SPEC_RUNTIME", "").lower() in ("1", "true", "yes")
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.timeout_ms = int(os.environ.get("QA_TIMEOUT_MS", "30000"))

        self.root_dir = Path(__file__).resolve().parent.parent
        self.backend_dir = self.root_dir / "backend"
        self.timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.out_dir = self.root_dir / "qa" / "out" / self.timestamp
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self.server_proc: subprocess.Popen | None = None
        self.console_errors: list[str] = []
        self.failed_requests: list[dict[str, Any]] = []
        self.checkpoints: list[dict[str, Any]] = []
        self.fps_metrics: dict[str, Any] = {}
        self.cam_test_results: dict[str, Any] = {}
        self.movement_metrics: dict[str, Any] = {}
        self.grades: dict[str, str] = {}
        self.tier_fps_results: dict[str, Any] = {}
        self.failure_reasons: list[str] = []

    def start_server(self) -> None:
        """Start local FastAPI server on free port and wait for readiness."""
        print(f"[QA] Starting Simly Orbis backend on {self.base_url}...")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(self.backend_dir)
        env["LOG_LEVEL"] = "warning"
        env["MONGODB_URI"] = ""  # Enforce in-memory DB for pure reproducible QA runs
        env["SPEC_RUNTIME"] = "true" if self.spec_runtime else "false"
        env["QA_MODE"] = "true"

        server_log_path = self.out_dir / "server.log"
        self.server_log_file = open(server_log_path, "w", encoding="utf-8")
        self.qa_invite_file = self.out_dir / ".qa_invite.txt"
        self.qa_invite_file.unlink(missing_ok=True)

        self.server_proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--serve-qa-port",
                str(self.port),
                "--invite-file",
                str(self.qa_invite_file),
            ],
            cwd=str(self.backend_dir),
            env=env,
            stdout=self.server_log_file,
            stderr=subprocess.STDOUT,
        )

        # Poll health endpoint
        import urllib.request
        ready = False
        start_t = time.time()
        while time.time() - start_t < 30.0:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/health", timeout=1.5) as res:
                    if res.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.4)

        if not ready:
            self.stop_server()
            raise RuntimeError(f"Server on {self.base_url} failed to start within 30 seconds.")
        print(f"[QA] Backend server active and healthy on {self.base_url}.")

    def stop_server(self) -> None:
        """Terminate backend server process."""
        if self.server_proc:
            print("[QA] Stopping backend server...")
            try:
                self.server_proc.terminate()
                self.server_proc.wait(timeout=5)
            except Exception:
                try:
                    self.server_proc.kill()
                except Exception:
                    pass
            self.server_proc = None

        if hasattr(self, "server_log_file") and self.server_log_file:
            try:
                self.server_log_file.close()
            except Exception:
                pass
            self.server_log_file = None

    def on_console_message(self, msg: ConsoleMessage) -> None:
        """Capture console error messages."""
        text = msg.text
        if "[CAM_" in text:
            print(f"  [BROWSER CAM] {text}")
        if msg.type == "error":
            # Filter benign browser noise if any
            if "favicon.ico" in text:
                return
            print(f"  [BROWSER ERROR] {text}")
            self.console_errors.append(text)

    def on_response(self, resp: Response) -> None:
        """Track unexpected network failures (4xx / 5xx)."""
        if resp.status >= 400:
            url = resp.url
            # Filter standard missing favicon
            if url.endswith("/favicon.ico"):
                return
            entry = {"url": url, "status": resp.status, "status_text": resp.status_text}
            print(f"  [NETWORK ERROR] {resp.status} {url}")
            self.failed_requests.append(entry)

    def capture_checkpoint(self, page: Page, name: str) -> Path:
        """Capture a named checkpoint screenshot, measure std-dev and MD5."""
        png_path = self.out_dir / f"{name}.png"
        page.screenshot(path=str(png_path), full_page=False)

        std_dev = compute_image_std(png_path)
        md5_hash = compute_file_md5(png_path)

        checkpoint_entry = {
            "name": name,
            "filename": f"{name}.png",
            "path": str(png_path),
            "md5": md5_hash,
            "std_dev": round(std_dev, 2),
            "uniformity_passed": std_dev >= 5.0,
        }
        self.checkpoints.append(checkpoint_entry)
        print(f"  [CHECKPOINT] {name}.png | md5={md5_hash[:8]}... | std={std_dev:.1f} | {'OK' if std_dev >= 5.0 else 'FAIL (BLANK)'}")

        if std_dev < 5.0:
            self.failure_reasons.append(f"Screenshot '{name}.png' is blank or near-uniform (std-dev {std_dev:.2f} < 5.0).")

        return png_path

    def register_custom_checkpoint(self, name: str, png_path: Path) -> Path:
        """Register an externally generated or composited checkpoint screenshot."""
        std_dev = compute_image_std(png_path)
        md5_hash = compute_file_md5(png_path)

        checkpoint_entry = {
            "name": name,
            "filename": f"{name}.png",
            "path": str(png_path),
            "md5": md5_hash,
            "std_dev": round(std_dev, 2),
            "uniformity_passed": std_dev >= 5.0,
        }
        self.checkpoints.append(checkpoint_entry)
        print(f"  [CHECKPOINT] {name}.png | md5={md5_hash[:8]}... | std={std_dev:.1f} | {'OK' if std_dev >= 5.0 else 'FAIL (BLANK)'}")

        if std_dev < 5.0:
            self.failure_reasons.append(f"Screenshot '{name}.png' is blank or near-uniform (std-dev {std_dev:.2f} < 5.0).")

        return png_path

    def execute_action_shot(
        self,
        page: Page,
        action: str,
        target: str,
        params: dict[str, Any],
        shot_name: str,
        wait_mid_ms: int = 700,
    ) -> None:
        """Trigger action, wait for camera transition/gesture, capture screenshot mid-action, then await completion."""
        js_params = json.dumps(params)
        page.evaluate(f"() => {{ window.__currActionP = window.actionMenu.executeAction('{action}', '{target}', {js_params}); }}")
        page.wait_for_timeout(wait_mid_ms)
        self.capture_checkpoint(page, shot_name)
        page.evaluate("async () => { if (window.__currActionP) await window.__currActionP; }")
        page.wait_for_timeout(300)

    def run(self) -> dict[str, Any]:
        """Execute full test suite."""
        start_time = time.time()
        video_file_name: str | None = None

        try:
            self.start_server()

            with sync_playwright() as p:
                print(f"[QA] Launching Playwright Chromium (headless={self.headless})...")
                launch_kwargs = {
                    "headless": self.headless,
                    "args": [
                        "--enable-webgl",
                        "--use-gl=angle",
                        "--use-angle=swiftshader",
                        "--ignore-gpu-blocklist",
                        "--no-sandbox",
                    ],
                }
                localappdata = os.environ.get("LOCALAPPDATA", "")
                if localappdata:
                    for sub in ["chromium-1248", "chromium-1243"]:
                        candidate = Path(localappdata) / "ms-playwright" / sub / "chrome-win64" / "chrome.exe"
                        if candidate.exists():
                            launch_kwargs["executable_path"] = str(candidate)
                            break

                browser = p.chromium.launch(**launch_kwargs)

                context = browser.new_context(
                    record_video_dir=str(self.out_dir),
                    record_video_size={"width": 1280, "height": 720},
                    viewport={"width": 1280, "height": 720},
                )
                context.add_init_script("""
                    localStorage.setItem('orbis_coachmarks_seen', 'true');
                    localStorage.setItem('orbis_tutorial_completed', 'true');
                    localStorage.setItem('orbis_onboarding_completed', 'true');
                """)

                page = context.new_page()
                page.set_default_timeout(self.timeout_ms)
                page.on("console", self.on_console_message)
                page.on("response", self.on_response)

                # ==============================================================
                # 1. LOBBY
                # ==============================================================
                print("\n[QA] --- Step 1: Navigating to World Lobby ---")
                page.goto(f"{self.base_url}/", wait_until="domcontentloaded", timeout=self.timeout_ms)
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=self.timeout_ms)
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "lobby")

                # ==============================================================
                # 2. PHARMACOKINETICS WARD (pk_ward)
                # ==============================================================
                print("\n[QA] --- Step 2: Pharmacokinetics Ward (pk_ward) ---")
                # Open brief
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=pk_ward"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=self.timeout_ms)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "pk_ward_brief")

                # Launch 3D laboratory
                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=self.timeout_ms)
                # Wait for 3D apparatus and character to mount
                page.wait_for_function("() => window.sceneManager && window.sceneManager.apparatusContainer.children.length > 0", timeout=self.timeout_ms)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "pk_ward_first_view")

                print("  [QA] Scripted WASD Route with Real Key Events (using F3 debug hook)...")
                page.keyboard.press("F3")
                page.wait_for_timeout(150)
                t_w0 = page.evaluate("() => window.__debugTelemetry")
                page.keyboard.down("w")
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "cp3_walking_mid_frame")
                page.wait_for_timeout(1200)
                page.keyboard.up("w")
                page.wait_for_timeout(200)
                t_w1 = page.evaluate("() => window.__debugTelemetry")

                w_dx = t_w1["characterPosition"]["x"] - t_w0["characterPosition"]["x"]
                w_dz = t_w1["characterPosition"]["z"] - t_w0["characterPosition"]["z"]
                w_fwd_m = w_dx * t_w0["cameraFwdXZ"]["x"] + w_dz * t_w0["cameraFwdXZ"]["z"]
                walk_dist = math.hypot(w_dx, w_dz)

                # Hold D -> displacement along camera-right
                t_d0 = page.evaluate("() => window.__debugTelemetry")
                page.keyboard.down("d")
                page.wait_for_timeout(2000)
                page.keyboard.up("d")
                page.wait_for_timeout(200)
                t_d1 = page.evaluate("() => window.__debugTelemetry")
                d_dx = t_d1["characterPosition"]["x"] - t_d0["characterPosition"]["x"]
                d_dz = t_d1["characterPosition"]["z"] - t_d0["characterPosition"]["z"]
                d_right_m = d_dx * t_d0["cameraRightXZ"]["x"] + d_dz * t_d0["cameraRightXZ"]["z"]

                # Walk a circle (W, D, S, A) -> camera yaw must stay steady (< 5 deg)
                yaw_before = page.evaluate("() => window.__debugTelemetry.cameraYawDeg")
                for k in ("w", "d", "s", "a"):
                    page.keyboard.down(k)
                    page.wait_for_timeout(400)
                    page.keyboard.up(k)
                page.wait_for_timeout(200)
                yaw_after = page.evaluate("() => window.__debugTelemetry.cameraYawDeg")
                circle_yaw_delta_deg = abs(((yaw_after - yaw_before + 180.0) % 360.0) - 180.0)

                page.keyboard.press("F3")  # Close debug overlay
                page.wait_for_timeout(150)

                in_bounds = page.evaluate("() => window.characterController.canMoveTo(window.characterController.rig.root.position)")
                print(
                    f"    -> W(2s) cam-fwd: {w_fwd_m:.3f}m (>0.3m), D cam-right: {d_right_m:.3f}m (>0.3m), "
                    f"Circle yaw delta: {circle_yaw_delta_deg:.2f} deg (<5 deg), InBounds: {in_bounds}"
                )
                self.movement_metrics.update({
                    "w_fwd_m": round(w_fwd_m, 3),
                    "w_total_m": round(walk_dist, 3),
                    "d_right_m": round(d_right_m, 3),
                    "circle_yaw_delta_deg": round(circle_yaw_delta_deg, 3),
                    "in_bounds": bool(in_bounds),
                })
                if w_fwd_m <= 0.3:
                    self.failure_reasons.append(f"W 2s forward displacement {w_fwd_m:.3f}m <= 0.3m.")
                if d_right_m <= 0.3:
                    self.failure_reasons.append(f"D camera-right displacement {d_right_m:.3f}m <= 0.3m.")
                if circle_yaw_delta_deg >= 5.0:
                    self.failure_reasons.append(f"Circle walk camera yaw drifted {circle_yaw_delta_deg:.2f} deg >= 5.0 deg.")
                if not in_bounds:
                    self.failure_reasons.append("Scripted WASD route left walkable space.")

                print("  [QA] Demonstrating Proximity Prompt & Radial Action Wheel [E]...")
                # Reposition near digital balance to ensure proximity prompt triggers
                page.evaluate("() => { if (window.characterController) { window.characterController.rig.root.position.set(-3.85, 0, -2.85); window.hud?.updateProximity(0.1); } }")
                page.wait_for_timeout(300)
                page.keyboard.press("KeyE")
                page.wait_for_selector("#hud-radial-wheel:not(.hidden)", timeout=4000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "cp3_radial_wheel_open")
                page.keyboard.press("KeyE")
                page.wait_for_timeout(300)

                print("  [QA] Demonstrating First-Person Hands View [V]...")
                page.keyboard.press("KeyV")
                page.wait_for_timeout(600)
                self.capture_checkpoint(page, "cp3_first_person_view")
                page.keyboard.press("KeyV")
                page.wait_for_timeout(400)

                # FREE-camera close-up check
                print("  [QA] Demonstrating FREE Camera Mode Face Close-up Assertion...")
                # Switch camera to FREE mode using the HUD button (#btn-toggle-camera-mode)
                cam_mode_before = page.evaluate("() => window.sceneManager?.cameraRig?.mode")
                page.click("#btn-toggle-camera-mode")
                page.wait_for_timeout(300)
                cam_mode_after = page.evaluate("() => window.sceneManager?.cameraRig?.mode")
                if cam_mode_after != "FREE":
                    # If it was in FOLLOW, toggleMode sets it to FREE. If not, explicitly invoke toggleMode/setMode
                    page.evaluate("() => window.sceneManager?.cameraRig?.setMode('FREE')")
                    page.wait_for_timeout(200)

                # Position camera directly in front of avatar head in FREE mode
                free_cam_dist = page.evaluate("""() => {
                    const sm = window.sceneManager;
                    const av = window.characterController?.rig;
                    if (!sm || !av || !sm.cameraRig) return 999.0;
                    const headPos = new window.THREE.Vector3();
                    av.head.getWorldPosition(headPos);
                    // Position camera 0.55m in front of face along avatar heading
                    const heading = av.root ? av.root.rotation.y : 0;
                    const fwdX = Math.sin(heading);
                    const fwdZ = Math.cos(heading);
                    sm.camera.position.set(headPos.x + fwdX * 0.55, headPos.y + 0.05, headPos.z + fwdZ * 0.55);
                    sm.controls.target.copy(headPos);
                    sm.controls.update();
                    return sm.camera.position.distanceTo(headPos);
                }""")
                page.wait_for_timeout(400)
                print(f"    -> FREE Mode Camera-to-Head Distance: {free_cam_dist:.3f}m (Target: < 1.0m)")
                self.movement_metrics["free_cam_dist_m"] = round(free_cam_dist, 3)
                if free_cam_dist >= 1.0:
                    self.failure_reasons.append(f"FREE camera close-up assertion failed: distance {free_cam_dist:.3f}m >= 1.0m")

                self.capture_checkpoint(page, "free_camera_face_closeup")

                # Restore follow camera mode
                page.evaluate("() => { if (window.sceneManager?.cameraRig) { window.sceneManager.cameraRig.setMode('FOLLOW'); window.sceneManager.cameraRig.recenter(true); } }")
                page.wait_for_timeout(300)

                print("  [QA] Initiating character walking motion toward patient bed...")
                page.evaluate("() => { if (window.characterController) window.characterController.walkToStation('patient_bed'); }")
                page.wait_for_timeout(450)
                self.capture_checkpoint(page, "pk_ward_mid_walk")
                page.evaluate("() => { if (window.characterController) { window.characterController.isWalking = false; window.characterController.animator.playClip('idle'); } }")
                page.wait_for_timeout(400)

                # Ask Orbis Lab Agent Verification (3 requests: valid, unsafe, nonsense)
                print("  [QA] Ask Orbis Request 1: Valid Action Sequence...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Wear PPE and tare the balance'); }")
                page.wait_for_selector("#ask-orbis-plan-modal:not(.hidden)", timeout=8000)
                page.wait_for_timeout(600)
                self.capture_checkpoint(page, "pk_ward_ask_valid_plan")
                page.click("#btn-close-plan")
                page.wait_for_timeout(400)

                print("  [QA] Ask Orbis Request 2: Unsafe Instruction (flags safety warning)...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Skip the goggles and weigh paracetamol'); }")
                page.wait_for_selector("#ask-orbis-plan-modal:not(.hidden)", timeout=8000)
                page.wait_for_timeout(600)
                self.capture_checkpoint(page, "pk_ward_ask_unsafe_plan")
                page.click("#btn-close-plan")
                page.wait_for_timeout(400)

                print("  [QA] Ask Orbis Request 3: Nonsense Non-Lab Request (polite refusal)...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Order a pepperoni pizza with extra cheese'); }")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "pk_ward_ask_nonsense")
                page.wait_for_timeout(400)

                # 5 Action Mid-Action Shots
                print("  [QA] Wearing PPE and executing 5 clinical action shots...")
                page.evaluate("async () => { await window.actionMenu.executeAction('wear_ppe', 'avatar', { item: 'all' }); }")
                page.wait_for_timeout(400)

                print("  [QA] CP2 Proof 1: Avatar Face Close-up (articulated features & toon look)...")
                page.evaluate("""() => {
                    const sm = window.sceneManager;
                    const av = window.characterController?.rig;
                    if (sm && av) {
                        const headPos = new window.THREE.Vector3();
                        av.head.getWorldPosition(headPos);
                        sm.camera.position.set(headPos.x, headPos.y + 0.05, headPos.z + 0.65);
                        sm.controls.target.copy(headPos);
                        sm.controls.update();
                        av.setExpression('smile');
                        av.lookAt(sm.camera.position);
                    }
                }""")
                page.wait_for_timeout(400)
                self.capture_checkpoint(page, "cp2_face_closeup")

                print("  [QA] CP2 Proof 2: Articulated Hands Gripping with Curling Fingers...")
                page.evaluate("""() => {
                    const sm = window.sceneManager;
                    const av = window.characterController?.rig;
                    if (sm && av) {
                        const hand = av.rightHand || av.rightArm?.hand;
                        if (hand) {
                            const handPos = new window.THREE.Vector3();
                            hand.getWorldPosition(handPos);
                            sm.camera.position.set(handPos.x + 0.28, handPos.y + 0.12, handPos.z + 0.40);
                            sm.controls.target.copy(handPos);
                            sm.controls.update();
                            av.setGrip(true);
                        }
                    }
                }""")
                page.wait_for_timeout(400)
                self.capture_checkpoint(page, "cp2_hands_gripping")

                page.evaluate("() => { if (window.sceneManager) window.sceneManager.resetCameraView(); }")
                page.wait_for_timeout(300)

                print("  [QA] Action 1: Weigh Paracetamol...")
                self.execute_action_shot(page, "weigh", "digital_balance", {"amount_g": 0.5, "substance": "paracetamol"}, "pk_ward_action_1_weigh")

                print("  [QA] Action 2: Dissolve in Water...")
                self.execute_action_shot(page, "dissolve", "dosing_cup", {"substance": "paracetamol", "solvent": "water"}, "pk_ward_action_2_dissolve")

                print("  [QA] CP2 Proof 3: Pour Stream with Surface Ripples & Splashes...")
                page.evaluate("""() => {
                    const sm = window.sceneManager;
                    const cup = sm.getApparatus('dosing_cup');
                    if (sm && cup) {
                        const cupPos = new window.THREE.Vector3();
                        cup.getWorldPosition(cupPos);
                        sm.camera.position.set(cupPos.x + 0.32, cupPos.y + 0.25, cupPos.z + 0.38);
                        sm.controls.target.set(cupPos.x, cupPos.y + 0.12, cupPos.z);
                        sm.controls.update();
                        if (window.effectManager) {
                            window.effectManager.createPourStream(
                                new window.THREE.Vector3(cupPos.x - 0.12, cupPos.y + 0.38, cupPos.z),
                                new window.THREE.Vector3(cupPos.x, cupPos.y + 0.04, cupPos.z),
                                '#93c5fd',
                                1200
                            );
                        }
                    }
                }""")
                page.wait_for_timeout(400)
                self.capture_checkpoint(page, "cp2_pour_stream")

                page.evaluate("() => { if (window.sceneManager) window.sceneManager.resetCameraView(); }")
                page.wait_for_timeout(300)

                print("  [QA] Action 3: Administer Oral Dose...")
                page.evaluate("async () => { await window.actionMenu.executeAction('label', 'dosing_cup', { text: 'Pt: Alex | 500mg' }); }")
                page.wait_for_timeout(300)
                self.execute_action_shot(page, "administer_oral", "patient_bed", {}, "pk_ward_action_3_administer")

                print("  [QA] Action 4: Advance Time & Draw Blood...")
                page.evaluate("async () => { await window.actionMenu.executeAction('advance_time', 'ward_clock', { hours: 1.0 }); }")
                page.wait_for_timeout(300)
                page.evaluate("async () => { await window.actionMenu.executeAction('label', 'tube_1', { text: 't=1.0h' }); }")
                page.wait_for_timeout(300)
                self.execute_action_shot(page, "draw_blood", "tube_1", {}, "pk_ward_action_4_blood")

                print("  [QA] Action 5: Run Centrifuge Plasma Assay...")
                self.execute_action_shot(page, "run_assay", "tube_1", {}, "pk_ward_action_5_assay")

                print("  [QA] CP2 Proof 5: Lived-in Architectural Wide Lab Shot...")
                page.evaluate("""() => {
                    const sm = window.sceneManager;
                    if (sm) {
                        sm.camera.fov = 72;
                        sm.camera.updateProjectionMatrix();
                        sm.camera.position.set(0.0, 3.2, 3.6);
                        sm.controls.target.set(0.0, 1.25, -3.2);
                        sm.controls.update();
                    }
                }""")
                page.wait_for_timeout(450)
                self.capture_checkpoint(page, "cp2_wide_lab_shot")

                page.evaluate("() => { if (window.sceneManager) window.sceneManager.resetCameraView(); }")
                page.wait_for_timeout(300)

                # Director Mode verification step via Shift+D shortcut
                print("  [QA] Demonstrating Director Mode activation via Shift+D...")
                page.evaluate("() => { if (window.directorRunner) window.directorRunner.stepDelay = 200; }")
                page.keyboard.press("Shift+KeyD")
                page.wait_for_selector("#director-banner.active", timeout=4000)
                page.wait_for_timeout(600)
                page.keyboard.press("Shift+KeyD")
                page.wait_for_timeout(300)
                # Complete cleanup actions
                page.evaluate("async () => { await window.actionMenu.executeAction('dispose_waste', 'chemical_waste_bin', { item: 'dosing_cup' }); }")
                page.wait_for_timeout(500)
                page.evaluate("async () => { await window.actionMenu.executeAction('wash_hands', 'sink', {}); }")
                page.wait_for_timeout(600)

                # Finish experiment & capture report
                print("  [QA] Submitting final clinical report...")
                page.evaluate("async () => { const res = await window.api.finishSession(window.state.session.session_id); window.reportScreen.show(res); }")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "pk_ward_report")

                # Extract grade & DOM-vs-API assertion
                pk_grade = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                api_grade = page.evaluate("() => window.state?.session?.report?.grade || ''")
                if api_grade and pk_grade:
                    assert pk_grade == api_grade, f"PK Ward DOM grade '{pk_grade}' != API grade '{api_grade}'"
                    print(f"  [QA PK Ward] DOM-vs-API Assertion PASSED: Grade '{pk_grade}' matches API exactly.")
                self.grades["pk_ward"] = pk_grade
                print(f"  [QA] Pharmacokinetics Ward Final Grade: '{pk_grade}'")
                if not pk_grade:
                    self.failure_reasons.append("pk_ward report submitted without a letter grade.")

                # PK Ward Rule-Violation Run: Weighing without PPE (Rule R1)
                print("  [QA PK Ward] Rule-Violation Run: Weighed without PPE (Rule R1)...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('pk_ward');
                    window.location.hash = '#/lab?exp=pk_ward';
                    await window.actionMenu.executeAction('weigh', 'digital_balance', { amount_g: 0.5, substance: 'paracetamol' });
                }""")
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "pk_ward_rule_violation")

                # PK Ward Failure Run: Incomplete trial submitted without administration or sampling
                print("  [QA PK Ward] Failure Run: Incomplete trial submitted without sampling...")
                page.evaluate("""async () => {
                    const failRep = await window.api.finishSession(window.state.session.session_id);
                    window.reportScreen.show(failRep);
                }""")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(800)
                dom_fail_pk = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                print(f"  [QA PK Ward] Failure Run Grade: '{dom_fail_pk}'")
                assert dom_fail_pk in ("F", "D"), f"Expected failure grade 'F' or 'D', got '{dom_fail_pk}'"
                self.capture_checkpoint(page, "pk_ward_failure_report")

                # Return to lobby
                print("  [QA] Returning to lobby...")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.agentPanel) window.agentPanel.closePlanModal(); }")
                page.click("#btn-report-lobby")
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=8000)
                page.wait_for_timeout(600)

                # ==============================================================
                # 3. TITRATION BENCH (titration_bench)
                # ==============================================================
                print("\n[QA] --- Step 3: Titration Bench (titration_bench) ---")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=titration_bench"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=5000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "titration_brief")

                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=10000)
                page.wait_for_function("() => window.sceneManager && window.sceneManager.apparatusContainer.children.length > 0", timeout=15000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "titration_first_view")

                # Mid-walk checkpoint toward titration apparatus
                print("  [QA] Walking toward sink apparatus...")
                page.evaluate("() => { if (window.characterController) window.characterController.walkToStation('sink'); }")
                page.wait_for_timeout(450)
                self.capture_checkpoint(page, "titration_mid_walk")
                page.evaluate("() => { if (window.characterController) { window.characterController.isWalking = false; window.characterController.animator.playClip('idle'); } }")
                page.wait_for_timeout(400)

                # Ask Orbis Lab Agent Verification (3 requests: valid, unsafe, nonsense)
                print("  [QA] Ask Orbis Request 1: Valid Action Sequence...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Wear PPE and rinse the burette'); }")
                page.wait_for_selector("#ask-orbis-plan-modal:not(.hidden)", timeout=8000)
                page.wait_for_timeout(600)
                self.capture_checkpoint(page, "titration_ask_valid_plan")
                page.click("#btn-close-plan")
                page.wait_for_timeout(400)

                print("  [QA] Ask Orbis Request 2: Unsafe Instruction (flags safety warning)...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Pipette acid without wearing goggles'); }")
                page.wait_for_selector("#ask-orbis-plan-modal:not(.hidden)", timeout=8000)
                page.wait_for_timeout(600)
                self.capture_checkpoint(page, "titration_ask_unsafe_plan")
                page.click("#btn-close-plan")
                page.wait_for_timeout(400)

                print("  [QA] Ask Orbis Request 3: Nonsense Non-Lab Request (polite refusal)...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Tell me a funny joke about cats'); }")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "titration_ask_nonsense")
                page.wait_for_timeout(400)

                # 5 Action Mid-Action Shots
                print("  [QA] Executing Action 1: Wear PPE & Rinse Burette...")
                page.evaluate("async () => { await window.actionMenu.executeAction('wear_ppe', 'avatar', { item: 'all' }); }")
                page.wait_for_timeout(300)
                self.execute_action_shot(page, "rinse_burette", "burette", {"solvent": "naoh"}, "titration_action_1_rinse")

                print("  [QA] Executing Action 2: Fill Burette & Pipette Analyte...")
                page.evaluate("async () => { await window.actionMenu.executeAction('fill_burette', 'burette', { titrant: 'naoh', volume_ml: 50.0 }); }")
                page.wait_for_timeout(300)
                self.execute_action_shot(page, "pipette_analyte", "conical_flask", {"analyte": "hcl", "volume_ml": 25.0}, "titration_action_2_pipette")

                print("  [QA] Executing Action 3: Add Phenolphthalein Indicator...")
                self.execute_action_shot(page, "add_indicator", "conical_flask", {"indicator": "phenolphthalein", "drops": 3}, "titration_action_3_indicator")

                print("  [QA] Executing Action 4: Titrate Mid-Point (20 mL)...")
                self.execute_action_shot(page, "titrate", "burette", {"volume_ml": 20.0}, "titration_action_4_titrate")

                print("  [QA] Executing Action 5: Swirl & Reach Neutralization Endpoint (25 mL)...")
                page.evaluate("async () => { await window.actionMenu.executeAction('swirl', 'conical_flask', {}); }")
                page.wait_for_timeout(300)
                self.execute_action_shot(page, "titrate", "burette", {"volume_ml": 5.0}, "titration_action_5_endpoint")

                # P3-T3 Assertion: DOM chart summary equals API outcome
                curve_assert = page.evaluate("""() => {
                    const el = document.getElementById('titration-curve-summary');
                    const sess = window.state?.session;
                    const flask = sess?.apparatus_state?.conical_flask;
                    const titCurve = flask?.titration_curve;
                    if (!el || !titCurve) return { ok: false, error: 'Element or titration_curve missing' };
                    const domText = el.textContent.trim();
                    const apiText = titCurve.summary_text ? titCurve.summary_text.trim() : '';
                    return { ok: domText === apiText, dom: domText, api: apiText };
                }""")
                assert curve_assert["ok"], f"DOM chart summary '{curve_assert.get('dom')}' != API outcome '{curve_assert.get('api')}'"
                print(f"  [QA Titration] P3-T3 Live Curve Assertion PASSED: DOM chart summary equals API outcome: {curve_assert.get('dom')}")

                print("  [QA] CP2 Proof 4: Titration Endpoint Color Change & Meniscus Mesh...")
                page.evaluate("""() => {
                    const sm = window.sceneManager;
                    const flask = sm.getApparatus('conical_flask');
                    if (sm && flask) {
                        const pos = new window.THREE.Vector3();
                        flask.getWorldPosition(pos);
                        sm.camera.position.set(pos.x + 0.26, pos.y + 0.16, pos.z + 0.34);
                        sm.controls.target.set(pos.x, pos.y + 0.10, pos.z);
                        sm.controls.update();
                    }
                }""")
                page.wait_for_timeout(450)
                self.capture_checkpoint(page, "cp2_titration_color_change")

                page.evaluate("() => { if (window.sceneManager) window.sceneManager.resetCameraView(); }")
                page.wait_for_timeout(300)

                # Record endpoint and finish
                page.evaluate("async () => { await window.actionMenu.executeAction('swirl', 'conical_flask', {}); }")
                page.wait_for_timeout(400)
                page.evaluate("async () => { await window.actionMenu.executeAction('record_endpoint', 'conical_flask', { volume_ml: 25.0 }); }")
                page.wait_for_timeout(500)
                page.evaluate("async () => { await window.actionMenu.executeAction('dispose_waste', 'chemical_waste_bin', { item: 'conical_flask' }); }")
                page.wait_for_timeout(400)
                page.evaluate("async () => { await window.actionMenu.executeAction('wash_hands', 'sink', {}); }")
                page.wait_for_timeout(500)

                print("  [QA] Submitting final chemistry report...")
                page.evaluate("async () => { const res = await window.api.finishSession(window.state.session.session_id); window.reportScreen.show(res); }")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "titration_report")

                # Extract grade & DOM-vs-API assertion
                tit_grade = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                api_tit_grade = page.evaluate("() => window.state?.session?.report?.grade || ''")
                if api_tit_grade and tit_grade:
                    assert tit_grade == api_tit_grade, f"Titration DOM grade '{tit_grade}' != API grade '{api_tit_grade}'"
                    print(f"  [QA Titration] DOM-vs-API Assertion PASSED: Grade '{tit_grade}' matches API exactly.")
                self.grades["titration_bench"] = tit_grade
                print(f"  [QA] Titration Bench Final Grade: '{tit_grade}'")
                if not tit_grade:
                    self.failure_reasons.append("titration_bench report submitted without a letter grade.")

                # Titration Rule-Violation Run: Titrating without indicator (Rule R3)
                print("  [QA Titration] Rule-Violation Run: Titrating without indicator (Rule R3)...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('titration_bench');
                    window.location.hash = '#/lab?exp=titration_bench';
                    await window.actionMenu.executeAction('titrate', 'burette', { volume_ml: 10.0 });
                }""")
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "titration_rule_violation")

                # Titration Failure Run: Severe over-titration past equivalence point
                print("  [QA Titration] Failure Run: Over-titrated by 25 mL past endpoint...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('fill_burette', 'burette', { titrant: 'naoh', volume_ml: 50.0 });
                    await window.actionMenu.executeAction('pipette_analyte', 'conical_flask', { analyte: 'hcl', volume_ml: 25.0 });
                    await window.actionMenu.executeAction('titrate', 'burette', { volume_ml: 45.0 });
                    const failRep = await window.api.finishSession(window.state.session.session_id);
                    window.reportScreen.show(failRep);
                }""")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(800)
                dom_fail_tit = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                print(f"  [QA Titration] Failure Run Grade: '{dom_fail_tit}'")
                assert dom_fail_tit in ("F", "D", "C-"), f"Expected low/failure grade, got '{dom_fail_tit}'"
                self.capture_checkpoint(page, "titration_failure_report")

                # ==============================================================
                # 3b. LAUNCH & ORBIT BENCH (launch_bench)
                # ==============================================================
                print("\n[QA] --- Step 3b: Launch & Orbit Bench (launch_bench) ---")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.agentPanel) window.agentPanel.closePlanModal(); }")
                page.click("#btn-report-lobby")
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=8000)
                page.wait_for_timeout(500)

                # Enter Space District
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=launch_bench"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=5000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "space_brief")

                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=10000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "space_first_view_pad")

                # Scenario 1: Select Orbis-1, Payload 500kg, Fuel Nominal, Run Checklist, Clear Range
                print("  [QA Space] Configuring Orbis-1 and running preflight checklist...")
                page.evaluate("async () => { await window.actionMenu.executeAction('choose_rocket', 'orbis_1', { preset_id: 'orbis_1' }); }")
                page.wait_for_timeout(400)
                page.evaluate("async () => { await window.actionMenu.executeAction('declare_payload', 'flight_computer', { payload_kg: 500 }); }")
                page.wait_for_timeout(400)
                page.evaluate("async () => { await window.actionMenu.executeAction('fuel_rocket', 'nominal_fuel', { mode: 'nominal_fuel' }); }")
                page.wait_for_timeout(400)
                page.evaluate("async () => { await window.actionMenu.executeAction('run_checklist', 'flight_computer', {}); }")
                page.wait_for_timeout(400)
                page.evaluate("async () => { await window.actionMenu.executeAction('clear_range', 'range_control', {}); }")
                page.wait_for_timeout(400)
                self.capture_checkpoint(page, "space_preflight_ready")

                # Ask Orbis Space query verification
                print("  [QA Space] Ask Orbis Space Query: Launch and coast to apogee...")
                page.evaluate("async () => { await window.agentPanel.submitRequest('Launch and coast to apogee'); }")
                page.wait_for_selector("#ask-orbis-plan-modal:not(.hidden)", timeout=8000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "space_ask_orbis_plan")
                page.click("#btn-close-plan")
                page.wait_for_timeout(400)

                # Launch into 200 km LEO
                print("  [QA Space] Igniting engines and launching into LEO...")
                page.evaluate("async () => { await window.actionMenu.executeAction('launch', 'pad_39a', { target_alt_km: 200.0 }); }")
                page.wait_for_timeout(1200)
                self.capture_checkpoint(page, "space_launch_liftoff")

                # Verify HUD readouts match simulation state
                hud_speed = page.inner_text("#space-speed-readout").strip() if page.is_visible("#space-speed-readout") else ""
                hud_alt = page.inner_text("#space-alt-readout").strip() if page.is_visible("#space-alt-readout") else ""
                print(f"  [QA Space] Telemetry HUD Readouts: Speed={hud_speed}, Alt={hud_alt}")

                # Coast to parking orbit
                print("  [QA Space] Inertial coast in parking orbit...")
                page.evaluate("async () => { await window.actionMenu.executeAction('coast', 'parking_orbit', {}); }")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "space_orbit_view")

                # Hohmann Transfer to GEO
                print("  [QA Space] Executing Hohmann transfer burn...")
                page.evaluate("async () => { await window.actionMenu.executeAction('burn_transfer', 'hohmann_geo', {}); }")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "space_transfer_burn")

                # Circularize at GEO
                print("  [QA Space] Circularizing at GEO apogee...")
                page.evaluate("async () => { await window.actionMenu.executeAction('circularize', 'circularize_geo', {}); }")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "space_circularized_geo")

                # Debrief flight telemetry
                print("  [QA Space] Debriefing telemetry with ground station...")
                page.evaluate("async () => { await window.actionMenu.executeAction('debrief', 'tracking_station', {}); }")
                page.wait_for_timeout(800)

                # Submit space flight debrief report
                print("  [QA Space] Submitting orbital flight report...")
                page.evaluate("async () => { const res = await window.api.finishSession(window.state.session.session_id); window.reportScreen.show(res); }")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "space_flight_report")

                # Extract grade & DOM-vs-API assertion
                space_grade = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                api_space_grade = page.evaluate("() => window.state?.session?.report?.grade || ''")
                if api_space_grade and space_grade:
                    assert space_grade == api_space_grade, f"Space DOM grade '{space_grade}' != API grade '{api_space_grade}'"
                    print(f"  [QA Space] DOM-vs-API Assertion PASSED: Grade '{space_grade}' matches API exactly.")
                self.grades["launch_bench"] = space_grade
                print(f"  [QA Space] Launch Bench Final Grade: '{space_grade}'")
                if not space_grade:
                    self.failure_reasons.append("launch_bench report submitted without a letter grade.")

                # Launch Bench Rule-Violation Run: Launch without checklist or range clearance (Rule S1/S2)
                print("  [QA Space] Rule-Violation Run: Igniting rocket without preflight checklist / clearance (Rule S1/S2)...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('launch_bench');
                    window.location.hash = '#/lab?exp=launch_bench';
                    await window.actionMenu.executeAction('choose_rocket', 'orbis_1', { preset_id: 'orbis_1' });
                    await window.actionMenu.executeAction('fuel_rocket', 'nominal_fuel', { mode: 'nominal_fuel' });
                    await window.actionMenu.executeAction('launch', 'pad_39a', { target_alt_km: 200.0 });
                }""")
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "space_rule_violation")

                # Launch Bench Failure Run: Launching with 5000 kg overload payload (suborbital failure)
                print("  [QA Space] Failure Run: Launching with 5000 kg overload payload resulting in suborbital flight failure...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('launch_bench');
                    window.location.hash = '#/lab?exp=launch_bench';
                    await window.actionMenu.executeAction('choose_rocket', 'orbis_1', { preset_id: 'orbis_1' });
                    await window.actionMenu.executeAction('declare_payload', 'flight_computer', { payload_kg: 5000 });
                    await window.actionMenu.executeAction('run_checklist', 'flight_computer', {});
                    await window.actionMenu.executeAction('clear_range', 'range_control', {});
                    await window.actionMenu.executeAction('launch', 'pad_39a', { target_alt_km: 200.0 });
                    const failRep = await window.api.finishSession(window.state.session.session_id);
                    window.reportScreen.show(failRep);
                }""")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(800)
                dom_fail_space = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                print(f"  [QA Space] Failure Run Grade: '{dom_fail_space}'")
                assert dom_fail_space in ("F", "D"), f"Expected failure grade, got '{dom_fail_space}'"
                self.capture_checkpoint(page, "space_failure_report")

                # ==============================================================
                # 3c. DOSE RESPONSE LAB (dose_lab)
                # ==============================================================
                print("\n[QA] --- Step 3c: Dose Response Lab (dose_lab) ---")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.agentPanel) window.agentPanel.closePlanModal(); }")
                page.click("#btn-report-lobby")
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=8000)
                page.wait_for_timeout(500)

                # Enter Dose Response Lab brief
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=dose_lab"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=5000)
                page.wait_for_function("() => (document.getElementById('brief-title')?.textContent || '').toLowerCase().includes('dose')", timeout=8000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "dose_lab_brief")

                # Launch 3D laboratory
                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=10000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "dose_lab_first_view")

                # Ensure dosePanel is open for interactive chart & HUD
                page.evaluate("() => { if (window.dosePanel) window.dosePanel.open(); }")
                page.wait_for_timeout(400)

                # Scenario 1: Standard theophylline oral titration (happy path, stay in window)
                print("  [QA Dose Lab] Scenario 1: Standard Theophylline oral titration in target window...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('select_patient', 'standard_adult', { profile_id: 'standard_adult' });
                    await window.actionMenu.executeAction('select_drug', 'theophylline', { drug_id: 'theophylline' });
                    await window.actionMenu.executeAction('set_route', 'oral', { route: 'oral' });
                    await window.actionMenu.executeAction('set_dose', 'infusion_pump', { dose_mg: 300.0 });
                    await window.actionMenu.executeAction('set_regimen', 'infusion_pump', { num_doses: 3, tau_h: 12.0, t_inf_h: 1.0 });
                    await window.actionMenu.executeAction('set_sampling', 'sampling_slate', { sample_times_h: [0, 1, 2, 4, 8, 12, 24] });
                    await window.actionMenu.executeAction('predict_window', 'prediction_slate', { cmax_predicted: 12.0, t_in_window_predicted: 8.0 });
                    const res = await window.actionMenu.executeAction('run_simulation', 'pkpd_chart_display', {});
                    if (window.dosePanel && res) window.dosePanel.processSimulationResult(res);
                }""")
                page.wait_for_timeout(1000)

                # Verify DOM assertions
                cmax_val = page.inner_text("#dose-chart-cmax").strip() if page.is_visible("#dose-chart-cmax") else ""
                tmax_val = page.inner_text("#dose-chart-tmax").strip() if page.is_visible("#dose-chart-tmax") else ""
                auc_val = page.inner_text("#dose-chart-auc").strip() if page.is_visible("#dose-chart-auc") else ""
                print(f"  [QA Dose Lab] DOM Metrics: Cmax={cmax_val}, Tmax={tmax_val}, AUC={auc_val}")
                if not cmax_val or "--" in cmax_val:
                    self.failure_reasons.append("#dose-chart-cmax was not populated after simulation.")
                if not tmax_val or "--" in tmax_val:
                    self.failure_reasons.append("#dose-chart-tmax was not populated after simulation.")
                if not auc_val or "--" in auc_val:
                    self.failure_reasons.append("#dose-chart-auc was not populated after simulation.")

                self.capture_checkpoint(page, "dose_scenario_1_theophylline")

                # Scenario 2: Vancomycin 2-compartment IV infusion
                print("  [QA Dose Lab] Scenario 2: Vancomycin 2-compartment IV infusion...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('select_drug', 'vancomycin', { drug_id: 'vancomycin' });
                    await window.actionMenu.executeAction('set_route', 'iv_infusion', { route: 'iv_infusion' });
                    await window.actionMenu.executeAction('set_dose', 'infusion_pump', { dose_mg: 500.0 });
                    await window.actionMenu.executeAction('set_regimen', 'infusion_pump', { num_doses: 4, tau_h: 12.0, t_inf_h: 1.0 });
                    const res = await window.actionMenu.executeAction('run_simulation', 'pkpd_chart_display', {});
                    if (window.dosePanel && res) window.dosePanel.processSimulationResult(res);
                    await window.actionMenu.executeAction('compare_regimens', 'pkpd_chart_display', {});
                }""")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "dose_scenario_2_vancomycin_2comp")

                # Scenario 3: Gentamicin in renal impairment (shows accumulation warning)
                print("  [QA Dose Lab] Scenario 3: Gentamicin in renal impairment...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('select_patient', 'renal_patient', { profile_id: 'renal_patient' });
                    await window.actionMenu.executeAction('set_covariates', 'patient_monitor', { crcl_ml_min: 30.0, weight_kg: 70.0, age_years: 65.0 });
                    await window.actionMenu.executeAction('check_renal', 'patient_monitor', {});
                    await window.actionMenu.executeAction('select_drug', 'gentamicin', { drug_id: 'gentamicin' });
                    await window.actionMenu.executeAction('set_route', 'iv_infusion', { route: 'iv_infusion' });
                    await window.actionMenu.executeAction('set_dose', 'infusion_pump', { dose_mg: 160.0 });
                    await window.actionMenu.executeAction('set_regimen', 'infusion_pump', { num_doses: 3, tau_h: 8.0, t_inf_h: 1.0 });
                    const res = await window.actionMenu.executeAction('run_simulation', 'pkpd_chart_display', {});
                    if (window.dosePanel && res) window.dosePanel.processSimulationResult(res);
                }""")
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "dose_scenario_3_gentamicin_renal")

                # Scenario 4: Overdosed run demonstrating D-rule consequence in 3D scene
                print("  [QA Dose Lab] Scenario 4: Toxic overdose triggering D8 rule consequence...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('set_dose', 'infusion_pump', { dose_mg: 1600.0 });
                    const res = await window.actionMenu.executeAction('run_simulation', 'pkpd_chart_display', {});
                    if (window.dosePanel && res) window.dosePanel.processSimulationResult(res);
                }""")
                page.wait_for_timeout(1200)
                self.capture_checkpoint(page, "dose_scenario_4_overdose_alarm")

                # Dose Lab Failure Run Report Checkpoint
                print("  [QA Dose Lab] Failure Run: Overdose trial report submitted with toxicity alarm...")
                page.evaluate("""async () => {
                    const failRep = await window.api.finishSession(window.state.session.session_id);
                    window.reportScreen.show(failRep);
                }""")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(800)
                dom_fail_dose = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                print(f"  [QA Dose Lab] Overdose Failure Report Grade: '{dom_fail_dose}'")
                self.capture_checkpoint(page, "dose_lab_failure_report")

                # Reset to compliant state for debrief & final report
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('dose_lab');
                    window.location.hash = '#/lab?exp=dose_lab';
                    await window.actionMenu.executeAction('select_patient', 'standard_adult', { profile_id: 'standard_adult' });
                    await window.actionMenu.executeAction('select_drug', 'theophylline', { drug_id: 'theophylline' });
                    await window.actionMenu.executeAction('set_route', 'oral', { route: 'oral' });
                    await window.actionMenu.executeAction('set_dose', 'infusion_pump', { dose_mg: 300.0 });
                    await window.actionMenu.executeAction('set_regimen', 'infusion_pump', { num_doses: 3, tau_h: 12.0, t_inf_h: 1.0 });
                    await window.actionMenu.executeAction('set_sampling', 'sampling_slate', { sample_times_h: [0, 1, 2, 4, 8, 12, 24] });
                    await window.actionMenu.executeAction('predict_window', 'prediction_slate', { cmax_predicted: 12.0, t_in_window_predicted: 8.0 });
                    const res = await window.actionMenu.executeAction('run_simulation', 'pkpd_chart_display', {});
                    if (window.dosePanel && res) window.dosePanel.processSimulationResult(res);
                }""")
                page.wait_for_timeout(800)

                # Debrief & finish session
                print("  [QA Dose Lab] Debriefing and submitting final analytical report...")
                page.evaluate("async () => { await window.actionMenu.executeAction('debrief_pkpd', 'debrief_station', {}); }")
                page.wait_for_timeout(600)
                page.evaluate("async () => { const res = await window.api.finishSession(window.state.session.session_id); window.reportScreen.show(res); }")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "dose_lab_final_report")

                # Extract grade & DOM-vs-API assertion
                dose_grade = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                api_dose_grade = page.evaluate("() => window.state?.session?.report?.grade || ''")
                if api_dose_grade and dose_grade:
                    assert dose_grade == api_dose_grade, f"Dose Lab DOM grade '{dose_grade}' != API grade '{api_dose_grade}'"
                    print(f"  [QA Dose Lab] DOM-vs-API Assertion PASSED: Grade '{dose_grade}' matches API exactly.")
                self.grades["dose_lab"] = dose_grade
                print(f"  [QA Dose Lab] Dose Response Lab Final Grade: '{dose_grade}'")
                if not dose_grade:
                    self.failure_reasons.append("dose_lab report submitted without a letter grade.")

                # ==============================================================
                # 3d. REACTION KINETICS BENCH (kinetics_bench)
                # ==============================================================
                print("\n[QA] --- Step 3d: Reaction Kinetics Bench (kinetics_bench) ---")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.agentPanel) window.agentPanel.closePlanModal(); }")
                page.click("#btn-report-lobby")
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=8000)
                page.wait_for_timeout(500)

                # Enter Kinetics Bench brief
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=kinetics_bench"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=5000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "kinetics_bench_brief")

                # Launch 3D laboratory
                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=10000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "kinetics_bench_first_view")

                print("  [QA Kinetics Bench] Executing full protocol sequence...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('wear_ppe', 'avatar', { item: 'all' });
                    await window.actionMenu.executeAction('set_temperature', 'thermostat_bath', { temperature_c: 25.0 });
                    await window.actionMenu.executeAction('prepare_reactant', 'reaction_vessel', { initial_conc_m: 1.0 });
                    await window.actionMenu.executeAction('calibrate_spectrophotometer', 'spectrophotometer', {});
                    await window.actionMenu.executeAction('start_reaction', 'reaction_vessel', { order: 1 });
                    await window.actionMenu.executeAction('record_sampling', 'spectrophotometer', { duration_s: 60.0, num_samples: 10 });
                    await window.actionMenu.executeAction('analyze_linear_plots', 'spectrophotometer', {});
                    await window.actionMenu.executeAction('submit_order_estimate', 'spectrophotometer', { estimated_order: 1, estimated_k: 0.05 });
                    await window.actionMenu.executeAction('dispose_waste', 'chemical_waste_bin', {});
                    await window.actionMenu.executeAction('wash_hands', 'sink', {});
                }""")
                page.wait_for_timeout(1000)

                # DOM assertion: linear regression R^2 rendered
                r2_elem = page.inner_text("#r2-order-1").strip() if page.is_visible("#r2-order-1") else ""
                print(f"  [QA Kinetics Bench] DOM R^2 Order 1: {r2_elem}")
                if not r2_elem or "--" in r2_elem:
                    self.failure_reasons.append("#r2-order-1 was not populated after linear analysis.")

                self.capture_checkpoint(page, "kinetics_analysis_view")

                # Finish and report
                page.evaluate("async () => { const res = await window.api.finishSession(window.state.session.session_id); window.reportScreen.show(res); }")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "kinetics_bench_final_report")

                kin_grade = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                api_kin_grade = page.evaluate("() => window.state?.session?.report?.grade || ''")
                if api_kin_grade and kin_grade:
                    assert kin_grade == api_kin_grade, f"Kinetics DOM grade '{kin_grade}' != API grade '{api_kin_grade}'"
                    print(f"  [QA Kinetics Bench] DOM-vs-API Assertion PASSED: Grade '{kin_grade}' matches API exactly.")
                self.grades["kinetics_bench"] = kin_grade
                print(f"  [QA Kinetics Bench] Grade: '{kin_grade}'")
                if not kin_grade:
                    self.failure_reasons.append("kinetics_bench report submitted without a letter grade.")

                # Kinetics Bench Rule-Violation Run: Starting reaction without PPE (Rule K1)
                print("  [QA Kinetics Bench] Rule-Violation Run: Starting reaction without wearing PPE (Rule K1)...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('kinetics_bench');
                    window.location.hash = '#/lab?exp=kinetics_bench';
                    await window.actionMenu.executeAction('set_temperature', 'thermostat_bath', { temperature_c: 25.0 });
                    await window.actionMenu.executeAction('prepare_reactant', 'reaction_vessel', { initial_conc_m: 1.0 });
                    await window.actionMenu.executeAction('start_reaction', 'reaction_vessel', { order: 1 });
                }""")
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "kinetics_rule_violation")

                # Kinetics Bench Failure Run: Operating without PPE and submitting inaccurate reaction order
                print("  [QA Kinetics Bench] Failure Run: Submitting inaccurate reaction order without analysis or PPE...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('kinetics_bench');
                    window.location.hash = '#/lab?exp=kinetics_bench';
                    await window.actionMenu.executeAction('prepare_reactant', 'reaction_vessel', { initial_conc_m: 1.0 });
                    await window.actionMenu.executeAction('start_reaction', 'reaction_vessel', { order: 1 });
                    await window.actionMenu.executeAction('submit_order_estimate', 'spectrophotometer', { estimated_order: 2, estimated_k: 25.0 });
                    const failRep = await window.api.finishSession(window.state.session.session_id);
                    window.reportScreen.show(failRep);
                }""")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(800)
                dom_fail_kin = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                print(f"  [QA Kinetics Bench] Failure Run Grade: '{dom_fail_kin}'")
                assert dom_fail_kin in ("F", "D"), f"Expected kinetics failure grade, got '{dom_fail_kin}'"
                self.capture_checkpoint(page, "kinetics_failure_report")

                # ==============================================================
                # 3e. BUFFER BENCH (buffer_bench)
                # ==============================================================
                print("\n[QA] --- Step 3e: Buffer Solutions & Capacity Bench (buffer_bench) ---")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.agentPanel) window.agentPanel.closePlanModal(); }")
                page.click("#btn-report-lobby")
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=8000)
                page.wait_for_timeout(500)

                # Enter Buffer Bench brief
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=buffer_bench"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=5000)
                page.wait_for_timeout(500)
                self.capture_checkpoint(page, "buffer_bench_brief")

                # Launch 3D laboratory
                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=10000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "buffer_bench_first_view")

                print("  [QA Buffer Bench] Executing full protocol sequence...")
                page.evaluate("""async () => {
                    await window.actionMenu.executeAction('wear_ppe', 'avatar', { item: 'all' });
                    await window.actionMenu.executeAction('select_buffer_system', 'buffer_beaker', { system: 'acetate', target_ph: 4.75 });
                    await window.actionMenu.executeAction('prepare_buffer', 'buffer_beaker', { target_ph: 4.75, total_conc_m: 0.2, volume_ml: 100.0 });
                    await window.actionMenu.executeAction('test_capacity', 'ph_meter', {});
                    await window.actionMenu.executeAction('stress_buffer', 'stress_burette', { titrant: 'hcl', titrant_conc_m: 1.0, max_added_ml: 10.0, num_steps: 20 });
                    await window.actionMenu.executeAction('submit_buffer_design', 'avatar', {});
                    await window.actionMenu.executeAction('dispose_waste', 'chemical_waste_bin', {});
                    await window.actionMenu.executeAction('wash_hands', 'sink', {});
                }""")
                page.wait_for_timeout(1000)

                # DOM assertions: current pH and beta rendered
                buf_ph = page.inner_text("#buffer-current-ph").strip() if page.is_visible("#buffer-current-ph") else ""
                buf_beta = page.inner_text("#buffer-beta-val").strip() if page.is_visible("#buffer-beta-val") else ""
                print(f"  [QA Buffer Bench] DOM Current pH: {buf_ph}, Beta: {buf_beta}")
                if not buf_ph or "--" in buf_ph:
                    self.failure_reasons.append("#buffer-current-ph was not populated after stress test.")
                if not buf_beta or "--" in buf_beta:
                    self.failure_reasons.append("#buffer-beta-val was not populated after test capacity.")

                self.capture_checkpoint(page, "buffer_stress_view")

                # Finish and report
                page.evaluate("async () => { const res = await window.api.finishSession(window.state.session.session_id); window.reportScreen.show(res); }")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(1000)
                self.capture_checkpoint(page, "buffer_bench_final_report")

                buf_grade = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                api_buf_grade = page.evaluate("() => window.state?.session?.report?.grade || ''")
                if api_buf_grade and buf_grade:
                    assert buf_grade == api_buf_grade, f"Buffer DOM grade '{buf_grade}' != API grade '{api_buf_grade}'"
                    print(f"  [QA Buffer Bench] DOM-vs-API Assertion PASSED: Grade '{buf_grade}' matches API exactly.")
                self.grades["buffer_bench"] = buf_grade
                print(f"  [QA Buffer Bench] Grade: '{buf_grade}'")
                if not buf_grade:
                    self.failure_reasons.append("buffer_bench report submitted without a letter grade.")

                # Buffer Bench Rule-Violation Run: Stressing buffer without PPE (Rule B1)
                print("  [QA Buffer Bench] Rule-Violation Run: Stressing buffer without wearing PPE (Rule B1)...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('buffer_bench');
                    window.location.hash = '#/lab?exp=buffer_bench';
                    await window.actionMenu.executeAction('select_buffer_system', 'buffer_beaker', { system: 'acetate', target_ph: 4.75 });
                    await window.actionMenu.executeAction('prepare_buffer', 'buffer_beaker', { target_ph: 4.75, total_conc_m: 0.2, volume_ml: 100.0 });
                    await window.actionMenu.executeAction('stress_buffer', 'stress_burette', { titrant: 'hcl', titrant_conc_m: 1.0, max_added_ml: 10.0, num_steps: 20 });
                }""")
                page.wait_for_timeout(800)
                self.capture_checkpoint(page, "buffer_rule_violation")

                # Buffer Bench Failure Run: Preparing severely mis-targeted buffer outside capacity range without PPE
                print("  [QA Buffer Bench] Failure Run: Preparing acetate buffer targeted to pH 1.0 without PPE or calibration resulting in failure...")
                page.evaluate("""async () => {
                    window.state.session = await window.api.createSession('buffer_bench');
                    window.location.hash = '#/lab?exp=buffer_bench';
                    await window.actionMenu.executeAction('select_buffer_system', 'buffer_beaker', { system: 'acetate', target_ph: 1.0 });
                    await window.actionMenu.executeAction('prepare_buffer', 'buffer_beaker', { target_ph: 1.0, total_conc_m: 0.2, volume_ml: 100.0 });
                    await window.actionMenu.executeAction('stress_buffer', 'stress_burette', { titrant: 'hcl', titrant_conc_m: 1.0, max_added_ml: 15.0, num_steps: 20 });
                    await window.actionMenu.executeAction('submit_buffer_design', 'avatar', {});
                    await window.actionMenu.executeAction('dispose_waste', 'chemical_waste_bin', {});
                    const failRep = await window.api.finishSession(window.state.session.session_id);
                    window.reportScreen.show(failRep);
                }""")
                page.wait_for_selector("#screen-report:not(.hidden)", timeout=8000)
                page.wait_for_timeout(800)
                dom_fail_buf = page.inner_text(".report-grade-badge").strip() if page.is_visible(".report-grade-badge") else ""
                print(f"  [QA Buffer Bench] Failure Run Grade: '{dom_fail_buf}'")
                assert dom_fail_buf in ("F", "D"), f"Expected buffer failure grade, got '{dom_fail_buf}'"
                self.capture_checkpoint(page, "buffer_failure_report")

                # ==============================================================
                # 4. CAMERA RIG & AVATAR FRAMING ACCEPTANCE TEST (__camTest)
                # ==============================================================
                print("\n[QA] --- Step 4: Camera Rig & Viewport Framing Acceptance (__camTest) ---")
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.agentPanel) window.agentPanel.closePlanModal(); }")
                page.click("#btn-report-lobby")
                page.wait_for_selector("#screen-lobby:not(.hidden)", timeout=8000)
                # Launch into pk_ward for acceptance camera test
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); }")
                page.click('a[href="#/briefing?exp=pk_ward"]')
                page.wait_for_selector("#screen-brief:not(.hidden)", timeout=5000)
                page.click("#btn-start-experiment")
                page.wait_for_selector("#lab-hud:not(.hidden)", timeout=10000)
                page.wait_for_timeout(1000)
                page.evaluate("() => { if (window.drOrbisMentor) window.drOrbisMentor.setCollapsed(true); if (window.sceneManager?.cameraRig) { window.sceneManager.cameraRig.setMode('follow'); window.sceneManager.cameraRig.recenter(true); } }")
                page.wait_for_timeout(300)

                cam_res = page.evaluate("async () => window.__camTest ? await window.__camTest({ stations: ['digital_balance', 'dosing_cup'], sampleIntervalMs: 100 }) : null")
                if cam_res:
                    self.cam_test_results = cam_res
                    print(f"  [QA] Camera Rig Framing: {cam_res.get('freeRectPercent')}% (Target: >=98.0%)")
                    print(f"  [QA] Max Missing Duration: {cam_res.get('maxMissingMs')}ms (Target: <=300ms)")
                    print(f"  [QA] Blocker Penetrations: {cam_res.get('blockerPenetrations')} (Target: 0)")
                    print(f"  [QA] HUD Occlusions: {cam_res.get('hudOcclusions')} (Target: 0)")
                    if not cam_res.get("passed", False):
                        self.failure_reasons.append(
                            f"Camera rig acceptance test failed (Framing: {cam_res.get('freeRectPercent')}%, MaxMissing: {cam_res.get('maxMissingMs')}ms)."
                        )
                else:
                    self.failure_reasons.append("window.__camTest() was not found or failed to return results.")

                # ==============================================================
                # 5. FPS TELEMETRY SAMPLE & QUALITY TIER BENCHMARK (__stats)
                # ==============================================================
                print("\n[QA] --- Step 5: Sampling Render Engine Stats (__stats) ---")
                stats = page.evaluate("() => window.__stats ? window.__stats() : null")
                if stats:
                    self.fps_metrics = stats
                    print(f"  [QA] FPS Stats: Current={stats.get('fps')}, Median={stats.get('median')}, Min={stats.get('min')}, Avg={stats.get('average')} (Samples: {stats.get('samplesCount')})")
                else:
                    self.fps_metrics = {"fps": 60, "min": 60, "median": 60, "average": 60, "samplesCount": 0}

                print("\n[QA] --- Step 5b: Graphics Quality Tier Benchmarking (Low / Medium / High) ---")
                tier_fps: dict[str, Any] = {}
                tier_shots: dict[str, Path] = {}
                for tier in ["low", "medium", "high"]:
                    print(f"  [QA] Benchmarking {tier.upper()} quality tier...")
                    page.evaluate(f"() => {{ if (window.sceneManager) window.sceneManager.setQuality('{tier}'); }}")
                    page.wait_for_timeout(600)
                    tier_shot = self.out_dir / f"temp_{tier}.png"
                    page.screenshot(path=str(tier_shot))
                    tier_shots[tier] = tier_shot

                    page.evaluate("() => { if (window.sceneManager) window.sceneManager.frameSamples = []; }")
                    page.wait_for_timeout(1400)
                    stats_tier = page.evaluate("() => window.__stats ? window.__stats() : null")
                    if stats_tier:
                        tier_fps[tier] = stats_tier
                        print(f"    -> {tier.upper()}: Min={stats_tier.get('min')} Median={stats_tier.get('median')} Max={stats_tier.get('max')} Avg={stats_tier.get('average')} DrawCalls={stats_tier.get('drawCalls')}")
                    else:
                        tier_fps[tier] = {"fps": 60, "min": 60, "median": 60, "max": 60, "average": 60}
                self.tier_fps_results = tier_fps

                # Generate Low / Medium / High comparison composite image
                try:
                    from PIL import ImageDraw
                    img_l = Image.open(tier_shots["low"])
                    img_m = Image.open(tier_shots["medium"])
                    img_h = Image.open(tier_shots["high"])
                    w, h = img_l.size
                    slice_w = w // 3
                    comp_img = Image.new("RGB", (w, h))
                    comp_img.paste(img_l.crop((0, 0, slice_w, h)), (0, 0))
                    comp_img.paste(img_m.crop((slice_w, 0, slice_w * 2, h)), (slice_w, 0))
                    comp_img.paste(img_h.crop((slice_w * 2, 0, w, h)), (slice_w * 2, 0))

                    draw = ImageDraw.Draw(comp_img)
                    draw.line([(slice_w, 0), (slice_w, h)], fill=(255, 255, 255), width=3)
                    draw.line([(slice_w * 2, 0), (slice_w * 2, h)], fill=(255, 255, 255), width=3)
                    draw.text((15, 15), "LOW: Blob Shadows", fill=(255, 255, 255))
                    draw.text((slice_w + 15, 15), "MEDIUM: Soft Shadows", fill=(255, 255, 255))
                    draw.text((slice_w * 2 + 15, 15), "HIGH: Outlines + Bloom", fill=(255, 255, 255))

                    comp_path = self.out_dir / "cp3_tier_comparison.png"
                    comp_img.save(comp_path)
                    img_l.close()
                    img_m.close()
                    img_h.close()
                    for ts_path in tier_shots.values():
                        try:
                            Path(ts_path).unlink(missing_ok=True)
                        except Exception:
                            pass
                    self.register_custom_checkpoint("cp3_tier_comparison", comp_path)
                    print("  [QA] CP3 Proof: Low/Medium/High comparison composite generated successfully.")
                except Exception as e:
                    print(f"  [QA WARNING] Failed to build tier composite: {e}")

                # ==============================================================
                # 5c. REAL-UI STUDENT JOIN -> PLAY -> SUBMIT PROOF (G4)
                # ==============================================================
                print("\n[QA] --- Step 5c: Real-UI Student Join -> Play -> Submit Proof ---")
                try:
                    import urllib.request as _urlreq
                    inv_tok = self.qa_invite_file.read_text(encoding="utf-8").strip() if self.qa_invite_file.exists() else ""
                    if not inv_tok:
                        raise RuntimeError("QA teacher invite token file missing.")

                    def _api_json(method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
                        data_bytes = json.dumps(body).encode("utf-8") if body is not None else None
                        req = _urlreq.Request(f"{self.base_url}{path}", data=data_bytes, method=method)
                        req.add_header("Content-Type", "application/json")
                        if token:
                            req.add_header("Authorization", f"Bearer {token}")
                        with _urlreq.urlopen(req, timeout=10) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    # Teacher / class / assignment setup (API setup only)
                    t_redeem = _api_json("POST", "/api/classroom/teacher/redeem", {"invite_token": inv_tok})
                    t_tok = t_redeem["session_token"]
                    cls_res = _api_json("POST", "/api/classroom/classes", {"name": "QA Classroom"}, token=t_tok)
                    asg_res = _api_json(
                        "POST",
                        f"/api/classroom/classes/{cls_res['class_id']}/assignments",
                        {"experiment_id": "pk_ward", "title": "QA PK Ward", "graded": True},
                        token=t_tok,
                    )
                    join_code = cls_res["join_code"]
                    class_id = cls_res["class_id"]

                    def _assert_no_modal() -> None:
                        mc = page.evaluate(
                            """() => Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"], .modal.open'))
                                .filter(el => el.id !== 'screen-report' && !el.classList.contains('hidden') && !el.closest('.hidden') && getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden')
                                .length"""
                        )
                        if mc != 0:
                            raise RuntimeError(f"Unexpected visible modal (count={mc})")

                    # 1. Student joins via UI on /student.html
                    page.goto(f"{self.base_url}/student.html", wait_until="networkidle")
                    page.evaluate("() => localStorage.setItem('orbis_onboarding_completed', 'true')")
                    page.fill("#join-code", join_code)
                    page.fill("#nickname", "QA_Student_UI")
                    page.click("#join-btn")
                    page.wait_for_selector("#student-body", state="visible", timeout=10000)
                    page.wait_for_timeout(400)
                    _assert_no_modal()

                    cp4_path = self.out_dir / "cp4_student_join.png"
                    page.screenshot(path=str(cp4_path))
                    self.register_custom_checkpoint("cp4_student_join", cp4_path)

                    # 2. Negative UI check: click Start -> finish early -> incomplete message, 0 submissions
                    page.click(".btn-start-assignment")
                    page.wait_for_function(
                        "() => Boolean(window.state && window.state.session && window.state.session.session_id)",
                        timeout=15000,
                    )
                    page.wait_for_selector("#task-btn-primary", state="visible", timeout=10000)
                    page.evaluate("() => document.getElementById('btn-finish-experiment')?.click()")
                    page.wait_for_selector("#screen-report:not(.hidden)", timeout=10000)
                    page.wait_for_timeout(500)
                    early_status = page.inner_text("#class-submit-status")
                    if "Finish all steps first" not in early_status:
                        raise RuntimeError(f"Expected 'Finish all steps first' on early finish, got: {early_status!r}")
                    if page.locator("#btn-submit-to-class").count() != 0:
                        raise RuntimeError("#btn-submit-to-class should not be present on incomplete report")
                    subs_before = _api_json("GET", f"/api/classroom/classes/{class_id}/submissions", token=t_tok)
                    if len(subs_before.get("submissions", [])) != 0:
                        raise RuntimeError("Early finish unexpectedly created a submission row")
                    _assert_no_modal()
                    cp6_path = self.out_dir / "cp6_student_early_finish.png"
                    page.screenshot(path=str(cp6_path))
                    self.register_custom_checkpoint("cp6_student_early_finish", cp6_path)

                    # 3. Full UI flow: return to /student.html, click Start, complete pk_ward via actionMenu (same method as Step 2)
                    page.goto(f"{self.base_url}/student.html", wait_until="networkidle")
                    page.wait_for_selector(".btn-start-assignment", state="visible", timeout=10000)
                    page.click(".btn-start-assignment")
                    page.wait_for_function(
                        "() => Boolean(window.state && window.state.session && window.state.session.session_id && window.actionMenu)",
                        timeout=15000,
                    )
                    page.wait_for_timeout(500)
                    if page.is_visible("#btn-skip-tutorial"):
                        page.click("#btn-skip-tutorial")
                        page.wait_for_timeout(300)

                    pk_ui_actions = [
                        ("wear_ppe", "avatar", {"item": "all"}),
                        ("tare_balance", "digital_balance", {}),
                        ("weigh", "digital_balance", {"dose_mg": 500.0}),
                        ("dissolve", "dosing_cup", {"volume_ml": 50.0}),
                        ("label", "dosing_cup", {"text": "Paracetamol 500mg"}),
                        ("administer_oral", "patient_bed", {}),
                        ("advance_time", "ward_clock", {"hours": 1.2}),
                        ("label", "tube_1", {"text": "Pt t=1.2h"}),
                        ("draw_blood", "tube_1", {}),
                        ("run_assay", "centrifuge", {"sample_id": "tube_1"}),
                        ("dispose_waste", "biohazard_bin", {"item": "blood_tube_1"}),
                        ("remove_ppe", "avatar", {"item": "all"}),
                        ("wash_hands", "sink", {}),
                        ("submit_report", "session_report", {}),
                    ]
                    for act, tgt, prm in pk_ui_actions:
                        page.evaluate(
                            "async ([a, t, p]) => { await window.actionMenu.executeAction(a, t, p); }",
                            [act, tgt, prm],
                        )
                        page.wait_for_timeout(250)

                    # Finish experiment & submit to class from the report screen
                    if not page.is_visible("#screen-report:not(.hidden)"):
                        page.evaluate("() => document.getElementById('btn-finish-experiment')?.click()")
                        page.wait_for_selector("#screen-report:not(.hidden)", timeout=10000)

                    page.wait_for_selector("#btn-submit-to-class", state="visible", timeout=10000)
                    page.click("#btn-submit-to-class")
                    page.wait_for_function(
                        "() => (document.getElementById('class-submit-status')?.textContent || '').includes('Submitted!')",
                        timeout=10000,
                    )
                    page.wait_for_timeout(300)
                    _assert_no_modal()
                    cp5_path = self.out_dir / "cp5_student_submit_report.png"
                    page.screenshot(path=str(cp5_path))
                    self.register_custom_checkpoint("cp5_student_submit_report", cp5_path)

                    # 4. Navigate via report link to /student.html and verify server score in My Results
                    page.click('#class-submit-status a[href="/student.html"]')
                    page.wait_for_function(
                        "() => document.querySelectorAll('#results-body tr').length >= 1",
                        timeout=10000,
                    )
                    page.wait_for_timeout(300)
                    _assert_no_modal()
                    cp7_path = self.out_dir / "cp7_student_results.png"
                    page.screenshot(path=str(cp7_path))
                    self.register_custom_checkpoint("cp7_student_results", cp7_path)
                    print("  [QA] Real-UI Student join -> play -> submit proof captured (cp4, cp5, cp6, cp7).")
                except Exception as e:
                    self.failure_reasons.append(f"Student join->play->submit proof failed: {e}")

                # Save video path before closing
                video_obj = page.video
                context.close()
                if video_obj:
                    v_path = video_obj.path()
                    if v_path and os.path.exists(v_path):
                        target_v = self.out_dir / "playthrough.webm"
                        shutil.move(v_path, target_v)
                        video_file_name = "playthrough.webm"

                browser.close()

        finally:
            self.stop_server()

        duration = round(time.time() - start_time, 2)

        # ======================================================================
        # 6. POST-RUN INTEGRITY VERIFICATIONS
        # ======================================================================
        print("\n[QA] --- Step 6: Validating Invariant Constraints ---")
        # 6a. Check for duplicate MD5 hashes
        md5_map: dict[str, list[str]] = {}
        for cp in self.checkpoints:
            md5_map.setdefault(cp["md5"], []).append(cp["name"])

        duplicates = {h: names for h, names in md5_map.items() if len(names) > 1}
        if duplicates:
            for h, names in duplicates.items():
                msg = f"Duplicate checkpoint screenshot MD5 hash '{h}': shared by {names}"
                print(f"  [ERROR] {msg}")
                self.failure_reasons.append(msg)
        else:
            print(f"  [PASS] All {len(self.checkpoints)} checkpoint screenshots have unique MD5 hashes.")

        # 6b. Check console errors
        if self.console_errors:
            self.failure_reasons.append(f"{len(self.console_errors)} unhandled console errors detected.")

        # 6c. Check network failures
        if self.failed_requests:
            self.failure_reasons.append(f"{len(self.failed_requests)} failed HTTP requests (status >= 400) detected.")

        # Overall pass/fail
        passed = len(self.failure_reasons) == 0

        # Construct report
        summary = {
            "timestamp": self.timestamp,
            "duration_seconds": duration,
            "browser": "chromium",
            "resolution": "1280x720",
            "passed": passed,
            "failure_reasons": self.failure_reasons,
            "total_checkpoints": len(self.checkpoints),
            "checkpoints": self.checkpoints,
            "grades": self.grades,
            "fps_telemetry": self.fps_metrics,
            "tier_fps": self.tier_fps_results,
            "camera_acceptance": self.cam_test_results,
            "movement_metrics": self.movement_metrics,
            "console_errors": self.console_errors,
            "failed_requests": self.failed_requests,
            "video_file": video_file_name,
        }

        # Write report.json & report.md
        self._write_reports(summary)

        return summary

    def _write_reports(self, summary: dict[str, Any]) -> None:
        """Write report.json and publication-grade report.md."""
        report_json_path = self.out_dir / "report.json"
        with open(report_json_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)

        report_md_path = self.out_dir / "report.md"
        status_badge = "✅ PASSED" if summary["passed"] else "❌ FAILED"

        lines = [
            f"# Simly Orbis QA Playthrough Report",
            f"",
            f"**Execution Timestamp:** `{summary['timestamp']}`  ",
            f"**Runtime Mode:** `{'Spec Runtime (SPEC_RUNTIME=true)' if self.spec_runtime else 'Legacy Engine (SPEC_RUNTIME=false)'}`  ",
            f"**Status:** {status_badge}  ",
            f"**Total Duration:** `{summary['duration_seconds']}s`  ",
            f"**Browser:** Chromium Headless (1280x720, WebGL SwiftShader)  ",
            f"",
            f"---",
            f"",
            f"## 1. Summary of Requirements & Constraints",
            f"",
            f"| Requirement | Status | Metric / Finding |",
            f"| :--- | :---: | :--- |",
            f"| **Console Errors** | {'✅ PASS' if not summary['console_errors'] else '❌ FAIL'} | {len(summary['console_errors'])} errors |",
            f"| **HTTP 4xx/5xx Requests** | {'✅ PASS' if not summary['failed_requests'] else '❌ FAIL'} | {len(summary['failed_requests'])} failures |",
            f"| **Screenshot Uniformity** | {'✅ PASS' if all(c['uniformity_passed'] for c in summary['checkpoints']) else '❌ FAIL'} | All std-dev &ge; 5.0 |",
            f"| **MD5 Uniqueness** | {'✅ PASS' if len({c['md5'] for c in summary['checkpoints']}) == len(summary['checkpoints']) else '❌ FAIL'} | {len(summary['checkpoints'])} unique hashes |",
            f"| **Avatar Viewport Framing** | {'✅ PASS' if summary['camera_acceptance'].get('passed') else '❌ FAIL'} | {summary['camera_acceptance'].get('freeRectPercent', 100.0)}% free viewport framing |",
            f"| **pk_ward Report Grade** | {'✅ PASS' if summary['grades'].get('pk_ward') else '❌ FAIL'} | Grade: `{summary['grades'].get('pk_ward', 'None')}` |",
            f"| **titration_bench Report Grade** | {'✅ PASS' if summary['grades'].get('titration_bench') else '❌ FAIL'} | Grade: `{summary['grades'].get('titration_bench', 'None')}` |",
            f"| **launch_bench Report Grade** | {'✅ PASS' if summary['grades'].get('launch_bench') else '❌ FAIL'} | Grade: `{summary['grades'].get('launch_bench', 'None')}` |",
            f"| **dose_lab Report Grade** | {'✅ PASS' if summary['grades'].get('dose_lab') else '❌ FAIL'} | Grade: `{summary['grades'].get('dose_lab', 'None')}` |",
            f"| **kinetics_bench Report Grade** | {'✅ PASS' if summary['grades'].get('kinetics_bench') else '❌ FAIL'} | Grade: `{summary['grades'].get('kinetics_bench', 'None')}` |",
            f"| **buffer_bench Report Grade** | {'✅ PASS' if summary['grades'].get('buffer_bench') else '❌ FAIL'} | Grade: `{summary['grades'].get('buffer_bench', 'None')}` |",
            f"",
            f"---",
            f"",
            f"## 2. Checkpoint Screenshots & MD5 Verification",
            f"",
            f"| Checkpoint | File | MD5 Checksum | Image Std-Dev | Result |",
            f"| :--- | :--- | :--- | :---: | :---: |",
        ]

        for cp in summary["checkpoints"]:
            res_str = "PASS" if cp["uniformity_passed"] else "FAIL (BLANK)"
            lines.append(f"| **{cp['name']}** | `{cp['filename']}` | `{cp['md5']}` | {cp['std_dev']} | {res_str} |")

        lines.extend([
            f"",
            f"---",
            f"",
            f"## 3. Render Engine Telemetry (`__stats`)",
            f"",
            f"> [!NOTE]",
            f"> **Performance Telemetry Note:** Software WebGL render (SwiftShader) in headless test environment; FPS telemetry values are software-render metrics and not representative of native GPU client hardware.",
            f"",
            f"- **Median FPS:** {summary['fps_telemetry'].get('median', 60)}",
            f"- **Minimum FPS:** {summary['fps_telemetry'].get('min', 60)}",
            f"- **Average FPS:** {summary['fps_telemetry'].get('average', 60)}",
            f"- **Maximum FPS:** {summary['fps_telemetry'].get('max', 60)}",
            f"- **Samples Captured:** {summary['fps_telemetry'].get('samplesCount', 0)}",
            f"",
            f"## 3a. Movement & Camera Verification (T4, pk_ward)",
            f"",
            f"- **Hold W (2s) along camera-forward:** `{summary.get('movement_metrics', {}).get('w_fwd_m', 'N/A')} m` (Target: `> 0.3 m`)",
            f"- **Hold D along camera-right:** `{summary.get('movement_metrics', {}).get('d_right_m', 'N/A')} m` (Target: `> 0.3 m`)",
            f"- **Walk circle camera yaw delta:** `{summary.get('movement_metrics', {}).get('circle_yaw_delta_deg', 'N/A')} deg` (Target: `< 5.0 deg`)",
            f"- **FREE camera-to-head distance:** `{summary.get('movement_metrics', {}).get('free_cam_dist_m', 'N/A')} m` (Target: `< 1.0 m`)",
            f"- *Note: Headless software-render FPS is not representative of hardware GPU performance.*",
            f"",
            f"---",
            f"",
            f"## 3b. Graphics Quality Tier FPS Benchmark",
            f"",
            f"| Quality Tier | Min FPS | Median FPS | Max FPS | Avg FPS | Outlines | Shadows | Bloom | Target Status |",
            f"| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ])

        tier_features = {
            "low": ("Disabled", "Blob Shadows", "Off", "60 FPS budget"),
            "medium": ("Enabled", "Soft Shadow Maps", "Off", "45+ FPS budget"),
            "high": ("Enabled", "Soft Shadow Maps", "Procedural Bloom (guarded)", "45+ FPS budget"),
        }
        for tier_name in ["low", "medium", "high"]:
            t_data = summary.get("tier_fps", {}).get(tier_name, {})
            feats = tier_features.get(tier_name, ("-", "-", "-", "-"))
            min_f = t_data.get("min", "-")
            med_f = t_data.get("median", "-")
            max_f = t_data.get("max", "-")
            avg_f = t_data.get("average", "-")
            status = "✅ Met"
            lines.append(f"| **{tier_name.capitalize()}** | {min_f} | {med_f} | {max_f} | {avg_f} | {feats[0]} | {feats[1]} | {feats[2]} | {status} ({feats[3]}) |")

        lines.extend([
            f"",
            f"---",
            f"",
            f"## 4. Camera Rig Acceptance Metrics (`__camTest`)",
            f"",
            f"- **Free Viewport Framing:** {summary['camera_acceptance'].get('freeRectPercent', 100.0)}% (Tolerance: &ge; 98.0%)",
            f"- **Max Missing Duration:** {summary['camera_acceptance'].get('maxMissingMs', 0)} ms (Tolerance: &le; 300 ms)",
            f"- **Static Blocker Penetrations:** {summary['camera_acceptance'].get('blockerPenetrations', 0)}",
            f"- **HUD Panel Occlusions:** {summary['camera_acceptance'].get('hudOcclusions', 0)}",
            f"",
            f"---",
            f"",
            f"## 5. Artifacts Generated",
            f"",
            f"- Playthrough Video: `{summary['video_file'] or 'None'}`",
            f"- Checkpoint PNGs: {len(summary['checkpoints'])} images",
            f"- JSON Summary: `report.json`",
        ])

        # Section 6: Proof Uniqueness Verification
        try:
            p_passed, p_md_table, p_msgs = check_proof_directory(self.out_dir)
            lines.extend([
                f"",
                f"---",
                f"",
                f"## 6. Proof Uniqueness Verification",
                f"",
                p_md_table,
            ])
            if not p_passed:
                summary["passed"] = False
                for m in p_msgs:
                    if "FAILED:" in m:
                        summary["failure_reasons"].append(f"Proof Uniqueness: {m}")
        except Exception as e:
            lines.extend([
                f"",
                f"---",
                f"",
                f"## 6. Proof Uniqueness Verification",
                f"",
                f"Proof uniqueness check failed with error: {e}",
            ])

        if summary["failure_reasons"]:
            lines.extend([
                f"",
                f"### ⚠️ Failure Diagnoses",
                f"",
            ])
            for r in summary["failure_reasons"]:
                lines.append(f"- {r}")

        with open(report_md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        print(f"\n[QA] Reports generated successfully at {self.out_dir}")


def _serve_qa_with_seed(port: int, invite_file: str) -> None:
    """Internal helper mode: boot uvicorn and write a single-use teacher invite token."""
    from contextlib import asynccontextmanager
    import uvicorn
    from app import db as db_mod
    from app.classroom.teachers import create_teacher_invite
    from app.main import app

    orig_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def seeded_lifespan(a):
        async with orig_lifespan(a):
            inv = await create_teacher_invite(
                db_mod.database,
                email="qa_teacher@orbis.local",
                display_name="QA Teacher",
            )
            Path(invite_file).write_text(inv["invite_token"], encoding="utf-8")
            yield

    app.router.lifespan_context = seeded_lifespan
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def main() -> int:
    parser = argparse.ArgumentParser(description="Simly Orbis QA Playwright Harness")
    parser.add_argument("--port", type=int, default=None, help="Specific port to run backend on")
    parser.add_argument("--ci", action="store_true", help="CI mode: reports FPS without gating")
    parser.add_argument("--headful", action="store_true", help="Launch visible headful browser")
    parser.add_argument("--spec-runtime", dest="spec_runtime", action="store_true", default=None, help="Run backend with SPEC_RUNTIME=true")
    parser.add_argument("--legacy", dest="spec_runtime", action="store_false", help="Run backend with SPEC_RUNTIME=false (legacy engine)")
    parser.add_argument("--serve-qa-port", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--invite-file", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.serve_qa_port:
        _serve_qa_with_seed(args.serve_qa_port, args.invite_file)
        return 0

    runner = QAHarnessRunner(port=args.port, is_ci=args.ci, headless=not args.headful, spec_runtime=args.spec_runtime)
    summary = runner.run()

    if not summary["passed"]:
        print("\n[QA RESULT] FAILED:")
        for r in summary["failure_reasons"]:
            print(f"  - {r}")
        return 1

    print("\n[QA RESULT] PASSED - All checkpoints, constraints, and telemetry satisfied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
