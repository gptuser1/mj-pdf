from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from releasing import project
from releasing.project import Version
from releasing.stores import GITLAB_PROJECT_ID

ROOT = project.REPOSITORY_ROOT
UNSIGNED_ARM64 = ROOT / "app" / "build" / "release-staging" / "apk" / "app-arm64-v8a-release-unsigned.apk"
UNSIGNED_UNIVERSAL = UNSIGNED_ARM64.with_name("app-universal-release-unsigned.apk")
SIZE_TOLERANCE = 0.15


@dataclass(frozen=True)
class Stage:
    name: str
    command: list[str]


@dataclass(frozen=True)
class Options:
    serials: list[str]
    lease_script: Path | None
    lease_agent: str | None


def stages(options: Options) -> list[Stage]:
    gradlew = str(ROOT / "gradlew")
    fleet = [sys.executable, str(ROOT / "testing" / "runner" / "fleet.py"), "--full",
             "--status-file", str(report_directory(project.current_version()) / "fleet-status.json")]
    for serial in options.serials:
        fleet += ["--serial", serial]
    if options.lease_script:
        fleet += ["--lease-script", str(options.lease_script)]
    if options.lease_agent:
        fleet += ["--lease-agent", options.lease_agent]
    return [
        Stage("release content check", [sys.executable, str(ROOT / "tools" / "release.py"), "check"]),
        Stage("unit tests and test compile", ["just", "--justfile", str(ROOT / "justfile"), "check"]),
        Stage("lint", [gradlew, "-p", str(ROOT), ":app:lintRelease"]),
        Stage("release build", ["just", "--justfile", str(ROOT / "justfile"), "build-release"]),
        Stage("debug hook guard", [str(ROOT / "testing" / "runner" / "release-guard.sh"), "--apk",
                                   str(UNSIGNED_UNIVERSAL)]),
        Stage("F-Droid recipe build", [sys.executable, str(ROOT / "tools" / "release.py"), "fdroid-build"]),
        Stage("APK size against the last release", [sys.executable, str(ROOT / "tools" / "release.py"),
                                                    "size-check"]),
        Stage("screenshot baselines audit", [sys.executable, str(ROOT / "testing" / "goldens" / "tools" / "check.py")]),
        Stage("full end to end run", fleet),
    ]


def report_directory(version: Version) -> Path:
    return ROOT / "work" / f"release-{version.name}" / "gate"


def previous_arm64_size(version: Version) -> tuple[str, int]:
    tag = project.previous_release_tag(version)
    if tag is None:
        raise RuntimeError(f"no release before {version.tag} to compare the APK size with")
    result = subprocess.run(["glab", "api", f"projects/{GITLAB_PROJECT_ID}/releases/{tag}"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"glab could not read the GitLab release {tag}")
    links = json.loads(result.stdout).get("assets", {}).get("links", [])
    link = next((link for link in links if link.get("url", "").endswith("/mj-pdf-arm64.apk")), None)
    if link is None:
        raise RuntimeError(f"the GitLab release {tag} has no mj-pdf-arm64.apk")
    response = requests.head(link["url"], allow_redirects=True, timeout=60)
    if response.status_code != 200 or "Content-Length" not in response.headers:
        raise RuntimeError(f"could not read the size of the {tag} arm64 APK")
    return tag, int(response.headers["Content-Length"])


def size_problems(new_size: int, old_size: int, tag: str) -> list[str]:
    change = (new_size - old_size) / old_size
    if abs(change) > SIZE_TOLERANCE:
        return [f"the arm64 APK is {new_size / 1e6:.1f} MB, {change:+.0%} against {old_size / 1e6:.1f} MB in {tag}, "
                f"more than {SIZE_TOLERANCE:.0%}"]
    return []


def size_check() -> tuple[list[str], str]:
    version = project.current_version()
    if not UNSIGNED_ARM64.is_file():
        return [f"no {UNSIGNED_ARM64.name}, run just build-release"], ""
    tag, old_size = previous_arm64_size(version)
    new_size = UNSIGNED_ARM64.stat().st_size
    return size_problems(new_size, old_size, tag), f"arm64 APK {new_size / 1e6:.1f} MB, {tag} {old_size / 1e6:.1f} MB"


def run(options: Options) -> tuple[bool, Path]:
    version = project.current_version()
    directory = report_directory(version)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "REPORT.md").unlink(missing_ok=True)
    summary = [f"# Release gate for {version.name}", "", f"Commit {project.git('rev-parse', 'HEAD')}", ""]
    passed = True
    for index, stage in enumerate(stages(options), 1):
        log = directory / f"{index:02d}-{stage.name.replace(' ', '-')}.log"
        print(f"[{index}] {stage.name}", flush=True)
        started = time.monotonic()
        with log.open("w", encoding="utf-8") as output:
            try:
                status = subprocess.run(stage.command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT).returncode
            except OSError as error:
                output.write(f"could not start {stage.command[0]}: {error}\n")
                status = 127
        minutes = (time.monotonic() - started) / 60
        result = "pass" if status == 0 else f"FAIL, exit {status}"
        summary.append(f"- {stage.name}: {result}, {minutes:.1f} min, log {log.name}")
        print(f"    {result}, {minutes:.1f} min", flush=True)
        if status != 0:
            passed = False
            summary += ["", f"Stopped at {stage.name}. Nothing was fixed or retried."]
            break
    summary += ["", "Verdict: " + ("PASS" if passed else "FAIL")]
    report = directory / "REPORT.md"
    report.write_text("\n".join(summary) + "\n", encoding="utf-8")
    return passed, report
