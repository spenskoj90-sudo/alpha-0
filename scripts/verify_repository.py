#!/usr/bin/env python3
"""Fail-closed repository policy checks used by local validation and CI."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SEMVER_RC = re.compile(r"^(\d+)\.(\d+)\.(\d+)-rc(\d+)$")


class Checks:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passes = 0

    def require(self, condition: bool, message: str) -> None:
        if condition:
            self.passes += 1
            print(f"PASS  {message}")
        else:
            self.failures.append(message)
            print(f"FAIL  {message}")


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def normalize_python_version(version: str) -> str:
    return re.sub(r"(?<=\d)rc(?=\d+$)", "-rc", version.lower())


def action_references() -> list[tuple[Path, int, str, str]]:
    references: list[tuple[Path, int, str, str]] = []
    pattern = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)(?:\s+#\s*(.+))?$")
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        for number, line in enumerate(workflow.read_text(encoding="utf-8").splitlines(), 1):
            match = pattern.match(line)
            if match:
                references.append((workflow, number, match.group(1), match.group(2) or ""))
    return references


def check_actions(checks: Checks) -> None:
    refs = action_references()
    checks.require(bool(refs), "workflow Action references discovered")
    for workflow, number, reference, comment in refs:
        label = f"{workflow.relative_to(ROOT)}:{number} immutable Action reference"
        if reference.startswith("./"):
            checks.require(True, label)
            continue
        if reference.startswith("docker://"):
            pinned = bool(re.search(r"@sha256:[0-9a-f]{64}$", reference))
        else:
            _, separator, revision = reference.rpartition("@")
            pinned = bool(separator and SHA40.fullmatch(revision))
        checks.require(pinned, label)
        checks.require(bool(comment.strip()), f"{workflow.relative_to(ROOT)}:{number} Action pin has readable version comment")


def check_workflow_boundaries(checks: Checks) -> None:
    workflow_text = {
        path.name: path.read_text(encoding="utf-8") for path in sorted(WORKFLOWS.glob("*.yml"))
    }
    for name, text in workflow_text.items():
        checks.require("permissions:" in text, f"{name} declares least-privilege permissions")

    exact_pr_checkout_ref = "ref: ${{ github.event.pull_request.head.sha || github.sha }}"
    pull_request_workflows = (
        "android-build.yml",
        "build.yml",
        "p1-evidence.yml",
        "packaged-companion.yml",
        "physical-test-apk.yml",
        "release-evidence.yml",
        "security.yml",
        "supply-chain-evidence.yml",
    )
    for name in pull_request_workflows:
        text = workflow_text[name]
        checkout_count = text.count("uses: actions/checkout@")
        exact_ref_count = text.count(exact_pr_checkout_ref)
        checks.require(checkout_count > 0, f"{name} contains a source checkout")
        checks.require(
            exact_ref_count == checkout_count,
            f"{name} binds every checkout to exact PR head / push SHA",
        )

    routine = ("build.yml", "android-build.yml", "p1-evidence.yml", "security.yml")
    forbidden = ("secrets.ANDROID_KEY", "assembleRelease", "sentinel-release.jks")
    for name in routine:
        text = workflow_text[name]
        checks.require(
            not any(value in text for value in forbidden),
            f"{name} does not access release-signing material",
        )

    candidate = workflow_text["release-candidate.yml"]
    checks.require("workflow_dispatch:" in candidate, "release-candidate workflow is manual")
    checks.require("pull_request:" not in candidate and "branches:" not in candidate, "release-candidate workflow is not routine branch CI")
    checks.require("source_sha:" in candidate, "release-candidate requires an explicit exact source SHA")
    checks.require("needs: presecret" in candidate, "release signing depends on the pre-secret evidence gate")
    try:
        candidate_presecret = candidate.split("  presecret:", 1)[1].split("  release-candidate:", 1)[0]
        candidate_signing = candidate.split("  release-candidate:", 1)[1]
    except IndexError:
        candidate_presecret = ""
        candidate_signing = ""
    checks.require(bool(candidate_presecret), "release-candidate has a distinct pre-secret job")
    checks.require("secrets." not in candidate_presecret, "release-candidate pre-secret job references no repository secrets")
    checks.require("release_lineage.py presecret" in candidate_presecret, "release-candidate pre-secret job verifies canonical main evidence")
    checks.require("ANDROID_KEYSTORE_BASE64" in candidate_signing, "release-candidate signing material is confined to the dependent signing job")
    checks.require(
        candidate_signing.find("Reconfirm canonical evidence before secret access")
        < candidate_signing.find("Decode release keystore")
        and candidate_signing.find("Reconfirm canonical evidence before secret access") >= 0,
        "release-candidate reconfirms evidence before first signing-secret access",
    )

    release = workflow_text["release.yml"]
    checks.require('tags: ["v*.*.*"]' in release, "release publication is version-tag scoped")
    checks.require("verify release tag version" in release.lower(), "release tag is checked against VERSION")
    checks.require("ANDROID_KEYSTORE_BASE64" not in release and "assembleRelease" not in release, "tag publication never re-signs the Android APK")
    checks.require("  verify-candidate:" in release and "  publish:" in release, "release separates candidate verification from publication authority")
    try:
        release_presecret = release.split("  presecret:", 1)[1].split("  verify-candidate:", 1)[0]
        release_verify = release.split("  verify-candidate:", 1)[1].split("  publish:", 1)[0]
        release_publish = release.split("  publish:", 1)[1]
    except IndexError:
        release_presecret = ""
        release_verify = ""
        release_publish = ""
    checks.require("contents: write" not in release_presecret + release_verify, "release preflight/candidate verification have no publication authority")
    checks.require("secrets." not in release_presecret + release_verify, "release preflight/candidate verification reference no repository secrets")
    checks.require("release_lineage.py fetch-candidate" in release_verify, "read-only release job verifies the signed candidate lineage")
    checks.require("contents: write" in release_publish, "only final release publication job receives contents write authority")
    checks.require("release_lineage.py" not in release_publish and "actions/checkout@" not in release_publish, "publication-authority job executes no repository code")
    checks.require("actions/download-artifact@" in release_publish, "publication-authority job consumes only preverified workflow artifact input")

    build = workflow_text["build.yml"]
    checks.require(
        "--cov-fail-under=85" in build,
        "non-PostgreSQL Core line coverage gate is at least 85%",
    )
    checks.require(
        "--cov-branch" in build and "line_min = 90.0" in build and "branch_min = 85.0" in build,
        "combined Core coverage measures branches and enforces 90% lines / 85% branches",
    )
    checks.require(
        "if line_pct < line_min or branch_pct < branch_min:" in build
        and "COMBINED_COVERAGE_GATE_FAILED" in build,
        "combined Core coverage gate fails closed below either threshold",
    )

    security = workflow_text["security.yml"]
    checks.require("ignore-unfixed: false" in security, "Trivy includes unfixed HIGH/CRITICAL findings")
    checks.require("severity: HIGH,CRITICAL" in security and "exit-code: 1" in security, "Trivy HIGH/CRITICAL gate fails closed")

    branch_hygiene = workflow_text["branch-hygiene.yml"]
    checks.require(
        "contents: read" in branch_hygiene and ": write" not in branch_hygiene
        and "persist-credentials: false" in branch_hygiene,
        "branch review has read-only authority and no persisted Git credentials",
    )
    checks.require(
        "push:\n    branches:\n      - main" in branch_hygiene
        and "workflow_dispatch:" in branch_hygiene
        and "\n    paths:" not in branch_hygiene,
        "branch review runs on main and manual requests",
    )
    checks.require(
        "ref: ${{ github.sha }}" in branch_hygiene
        and 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in branch_hygiene
        and 'test "$GITHUB_REF" = "refs/heads/main"' in branch_hygiene,
        "branch review validates the exact main source identity",
    )
    checks.require(
        "gh api --method GET --paginate --slurp" in branch_hygiene
        and '"REVIEW_REQUIRED"' in branch_hygiene
        and '"deleted": 0' in branch_hygiene
        and not any(command in branch_hygiene for command in (
            "git push", "--delete", "delete_exact_ref", ": write",
        )),
        "branch review reports paginated inventory without a deletion path",
    )
    for name, text in workflow_text.items():
        for block in re.findall(r"(?m)^concurrency:\n((?:  .+\n)+)", text):
            cancellation = re.search(r"cancel-in-progress: (.+)", block)
            value = cancellation.group(1) if cancellation else "false"
            checks.require(
                value in ("false", "${{ github.event_name == 'pull_request' && github.run_attempt == 1 }}"),
                f"{name} never auto-cancels non-PR runs in progress",
            )
            if value != "false":
                checks.require(
                    "github.event_name == 'pull_request' && github.run_attempt == 1 && github.event.pull_request.number || github.run_id" in block,
                    f"{name} isolates pending non-PR runs with a unique run ID",
                )
            else:
                checks.require(
                    "queue: max" in block or "github.run_id" in block,
                    f"{name} retains pending runs (bounded queue or unique group)",
                )


def check_web(checks: Checks) -> None:
    package = json.loads(read("web/package.json"))
    lock = json.loads(read("web/package-lock.json"))
    root_lock = lock.get("packages", {}).get("", {})
    checks.require(lock.get("lockfileVersion", 0) >= 3, "npm lockfile format is deterministic")
    checks.require(lock.get("version") == package.get("version"), "npm package and lockfile versions agree")
    checks.require(root_lock.get("dependencies") == package.get("dependencies"), "npm locked runtime dependency declarations agree")
    checks.require(root_lock.get("devDependencies") == package.get("devDependencies"), "npm locked development dependency declarations agree")

    site_package = json.loads(read("site/package.json"))
    site_lock = json.loads(read("site/package-lock.json"))
    site_root_lock = site_lock.get("packages", {}).get("", {})
    checks.require(site_package.get("name") == "sentinel-public-site", "public site has a distinct package identity")
    checks.require(site_lock.get("lockfileVersion", 0) >= 3, "public-site npm lockfile format is deterministic")
    checks.require(site_lock.get("version") == site_package.get("version"), "public-site package and lockfile versions agree")
    checks.require(site_root_lock.get("dependencies") == site_package.get("dependencies"), "public-site locked runtime dependency declarations agree")
    checks.require(site_root_lock.get("devDependencies") == site_package.get("devDependencies"), "public-site locked development dependency declarations agree")
    checks.require(site_package.get("dependencies") == package.get("dependencies"), "public site stays on the validated Web runtime dependency line")
    shared_tooling = {key: value for key, value in package.get("devDependencies", {}).items() if key != "@playwright/test"}
    checks.require(site_package.get("devDependencies") == shared_tooling, "public site stays on the validated shared Web tooling dependency line")
    checks.require(package.get("devDependencies", {}).get("@playwright/test") == "1.63.0", "product browser runner is pinned to Playwright 1.63.0")
    checks.require('output: "export"' in read("site/next.config.mjs"), "public site is a static export with no application server boundary")
    checks.require(not (ROOT / "site" / "app" / "api").exists(), "public site exposes no account/session/billing/admin API routes")

    build = read(".github/workflows/build.yml")
    p1 = read(".github/workflows/p1-evidence.yml")
    security = read(".github/workflows/security.yml")
    checks.require("npm install" not in build + p1 + security, "validation workflows do not resolve web dependencies with npm install")
    checks.require("npm ci" in build and "npm test" in build, "Web build gates deterministic install and Vitest")
    checks.require("npm run test:coverage" in build, "Web build enforces measured API/server coverage")
    checks.require("working-directory: site" in build and "Build static public site" in build, "Web build also lints and builds the isolated public site")
    checks.require("Audit public-site dependencies" in security, "Security workflow audits public-site dependencies")
    checks.require("npm ci" in p1 and "npm ci" in security, "security/evidence workflows use npm ci")

    checks.require(
        package.get("devDependencies", {}).get("@vitest/coverage-v8") == "5.0.3",
        "Web pins the Vitest V8 coverage provider to the Vitest release line",
    )
    checks.require(
        package.get("scripts", {}).get("test:coverage") == "vitest run --coverage",
        "Web exposes the deterministic coverage entrypoint",
    )
    vitest = read("web/vitest.config.mts")
    checks.require(
        "include: ['app/api/**/*.ts']" in vitest
        and "statements: 85" in vitest
        and "lines: 85" in vitest
        and "functions: 85" in vitest
        and "branches: 80" in vitest,
        "Web API/server coverage hard-gates 85% statements/lines/functions and 80% branches",
    )
    checks.require(
        "'app/api/_lib/core-session.ts'" in vitest
        and "'app/api/session/**/*.ts'" in vitest
        and "'app/api/billing/**/*.ts'" in vitest
        and "branches: 85" in vitest
        and "lines: 90" in vitest,
        "Web critical auth/session/billing coverage has a 90% line/function and 85% branch floor",
    )


def check_versions(checks: Checks) -> None:
    canonical = read("VERSION").strip().lower()
    checks.require(bool(SEMVER_RC.fullmatch(canonical)), "VERSION uses canonical release-candidate SemVer")

    package = json.loads(read("web/package.json"))["version"].lower()
    site_package = json.loads(read("site/package.json"))["version"].lower()
    pyproject = read("server/pyproject.toml")
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    python_version = normalize_python_version(match.group(1)) if match else ""
    android = read("app/build.gradle.kts")
    main = read("server/app/main.py")

    checks.require(package == canonical, "web version matches VERSION")
    checks.require(site_package == canonical, "public-site version matches VERSION")
    checks.require(python_version == canonical, "Core package version matches VERSION")
    checks.require(read(".node-version").strip() == "24.21.0", "Node runtime is pinned to 24.21.0 LTS")
    checks.require(read(".python-version").strip() == "3.14.7", "Python runtime is pinned to 3.14.7")
    runtime_workflows = (
        "deploy.yml",
        "release.yml",
        "release-evidence.yml",
        "release-candidate.yml",
        "final-release-acceptance.yml",
        "staging-mfa-acceptance.yml",
    )
    for workflow_name in runtime_workflows:
        workflow = read(f".github/workflows/{workflow_name}")
        checks.require(
            "Setup Python 3.12" not in workflow
            and "Setup Python 3.14.7" in workflow
            and 'python-version: "3.14.7"' in workflow,
            f"{workflow_name} uses and truthfully labels the pinned Python 3.14.7 runtime",
        )
    performance = read("docs/SENTINEL_PERFORMANCE_BASELINE.md")
    checks.require(
        "JDK 25 LTS for Gradle/CI" in performance
        and "Python 3.14.7" in performance
        and "Core tests and coverage job, Python 3.12" not in performance,
        "active performance contract names the current CI runtimes",
    )
    web_package = json.loads(read("web/package.json"))
    checks.require(web_package.get("engines", {}).get("node") == "24.x", "Web declares Node 24 LTS")
    checks.require(
        web_package.get("scripts", {}).get("start") == "next start -H 0.0.0.0",
        "Web runtime binds Next to the external service interface explicitly",
    )
    checks.require(web_package.get("dependencies", {}).get("next") == "16.4.6", "Web pins Next.js 16.4.6")
    checks.require(web_package.get("dependencies", {}).get("react") == "19.3.0", "Web pins React 19.3.0")
    checks.require(web_package.get("devDependencies", {}).get("typescript") == "6.0.3", "Web pins TypeScript 6.0.3")
    checks.require(web_package.get("devDependencies", {}).get("eslint") == "9.39.5", "Web uses Next-compatible ESLint 9.39.5")
    site_web_package = json.loads(read("site/package.json"))
    checks.require(site_web_package.get("engines", {}).get("node") == "24.x", "Public site declares Node 24 LTS")
    checks.require(site_web_package.get("dependencies", {}).get("next") == "16.4.6", "Public site pins Next.js 16.4.6")
    checks.require(site_web_package.get("dependencies", {}).get("react") == "19.3.0", "Public site pins React 19.3.0")
    checks.require(site_web_package.get("devDependencies", {}).get("typescript") == "6.0.3", "Public site pins TypeScript 6.0.3")
    checks.require("node:24.21.0-alpine3.24@sha256:" in read("web/Dockerfile"), "Web image pins Node 24.21.0 by digest")
    checks.require("python:3.14.7-slim@sha256:" in read("server/Dockerfile"), "Core image pins Python 3.14.7 by digest")
    launcher = json.loads(read("launcher/package.json"))
    checks.require(launcher.get("engines", {}).get("node") == "24.x", "Launcher declares Node 24 LTS")
    checks.require(launcher.get("dependencies", {}).get("electron") == "44.7.2", "Launcher pins Electron 44.7.2")
    checks.require(launcher.get("sentinelPackaging", {}).get("electronVersion") == "44.7.2", "Launcher packaging pins Electron 44.7.2")
    packaging = launcher["sentinelPackaging"]
    host_contract = read("docs/PACKAGED_COMPANION_HOST_ACCEPTANCE_V1.md")
    checks.require(
        f'- Electron runtime: exactly `{packaging["electronVersion"]}`' in host_contract
        and f'- official upstream asset: `electron-v{packaging["electronVersion"]}-win32-x64.zip`' in host_contract
        and f'- expected upstream SHA-256: `{packaging["electronWin32X64Sha256"]}`' in host_contract,
        "Packaged-host acceptance contract matches executable runtime pins",
    )
    checks.require('implementation("io.sentry:sentry-android:8.60.0")' in android, "Android pins Sentry 8.60.0")
    checks.require('implementation("androidx.navigation:navigation-compose:2.10.2")' in android, "Android pins Navigation Compose 2.10.2")
    checks.require('"httpx2==2.13.1"' in pyproject, "Core test tooling pins httpx2 2.13.1")
    checks.require('"sqlalchemy==2.0.54"' in pyproject, "Core retains validated SQLAlchemy 2.0.54 RC line")
    checks.require('androidTestImplementation("androidx.test.ext:junit:1.3.0")' in android, "Android test JUnit is current stable")
    checks.require('androidTestImplementation("androidx.test:runner:1.7.0")' in android, "Android test runner is current stable")
    checks.require('androidTestImplementation("androidx.test.espresso:espresso-core:3.7.0")' in android, "Android Espresso is current stable")
    checks.require("from app.version import APP_VERSION" in main, "API runtime version uses canonical resolver")
    version_module = read("server/app/version.py")
    checks.require('Path(__file__).resolve().parents[2] / "VERSION"' in version_module, "source runtime version reads VERSION")
    checks.require('distribution_version(_PACKAGE_NAME)' in version_module, "installed runtime version uses package metadata")
    checks.require(
        'versionName = rootProject.file("VERSION").readText().trim()' in android,
        "Android versionName reads VERSION",
    )
    canonical_version_code = re.search(r"^val canonicalVersionCode\s*=\s*(\d+)\s*$", android, re.MULTILINE)
    checks.require(
        bool(canonical_version_code and int(canonical_version_code.group(1)) > 0),
        "Android canonical versionCode is positive and explicit",
    )
    checks.require(
        "versionCode = if (physicalTestRequested) physicalTestVersionCode else canonicalVersionCode" in android,
        "Android versionCode selects canonical or physical-test identity explicitly",
    )
    checks.require(
        'providers.environmentVariable("SENTINEL_PHYSICAL_TEST_VERSION_CODE")' in android
        and "physicalTestVersionCodeRaw.toIntOrNull()" in android
        and "if (physicalTestVersionCode <= 0)" in android,
        "Android physical-test versionCode override rejects missing/non-positive identity",
    )
    for workflow_name in ("physical-test-apk.yml",):
        workflow = read(f".github/workflows/{workflow_name}")
        checks.require(
            "value=$((100000000 + GITHUB_RUN_NUMBER))" in workflow
            and 'SENTINEL_PHYSICAL_TEST_VERSION_CODE=$value' in workflow,
            f"{workflow_name} derives monotonic physical-test versionCode from GitHub run number",
        )

    physical_routine = read(".github/workflows/physical-test-apk.yml")
    physical_update = read(".github/workflows/physical-test-update-apk.yml")
    checks.require(
        "previous_version_code:" in physical_update
        and "PREVIOUS_VERSION_CODE: ${{ inputs.previous_version_code }}" in physical_update
        and 'python scripts/physical_test_version.py --previous-version-code "$PREVIOUS_VERSION_CODE"' in physical_update
        and "100000000 + GITHUB_RUN_NUMBER" not in physical_update,
        "stable update version allocation advances past a confirmed baseline across workflow counters",
    )
    checks.require(
        '--signer-sha256 "$SENTINEL_PHYSICAL_TEST_SIGNER_SHA256"' in physical_routine
        and "physical-test-signer.txt" in physical_routine,
        "routine physical-test artifact retains signer identity evidence",
    )
    checks.require(
        "vars.PHYSICAL_TEST_SIGNER_SHA256" in physical_update
        and '--expected-signer-sha256 "$PHYSICAL_TEST_EXPECTED_SIGNER_SHA256"' in physical_update
        and '--signer-sha256 "$SENTINEL_PHYSICAL_TEST_SIGNER_SHA256"' in physical_update,
        "stable physical-test update requires pinned signer continuity evidence",
    )
    checks.require(
        "vars.SENTINEL_VK_CLIENT_ID" in physical_routine
        and '--vk-client-id "$PHYSICAL_TEST_VK_CLIENT_ID"' in physical_routine
        and "vk_client_id:" in physical_update
        and '--vk-client-id "$PHYSICAL_TEST_VK_CLIENT_ID"' in physical_update,
        "physical-test artifacts bind the optional public VK application identity into exact callback evidence",
    )
    release_candidate = read(".github/workflows/release-candidate.yml")
    checks.require(
        "vk_client_id:" in release_candidate
        and "SENTINEL_VK_CLIENT_ID: ${{ inputs.vk_client_id }}" in release_candidate
        and 'grep -F -- "vk${VK_CLIENT_ID}://vk.ru/blank.html"' in release_candidate,
        "signed release candidate validates the selected public VK callback identity in compiled APK bytes",
    )

    wrapper = read("gradle/wrapper/gradle-wrapper.properties")
    checksum = re.search(r"^distributionSha256Sum=([0-9a-f]{64})$", wrapper, re.MULTILINE)
    checks.require(bool(checksum), "Gradle distribution has an explicit SHA-256 checksum")
    checks.require(
        bool(checksum and checksum.group(1) in read("gradlew")),
        "Gradle bootstrap verifies the configured distribution checksum",
    )


def check_governance(checks: Checks) -> None:
    required_status = {
        "HANDOVER_DOCUMENT.md": "Status: HISTORICAL",
        "docs/AUDIT_CLOSURE_2026-08-13.md": "Status: HISTORICAL",
        "docs/SENTINEL_AUDIT_2026-08-25.md": "Status: HISTORICAL",
        "docs/SENTINEL_FINAL_AUDIT_2026-08-26.md": "Status: HISTORICAL",
        "docs/SENTINEL_SECURITY_BOUNDARY_AUDIT_ISSUE9.md": "Status: HISTORICAL",
        "docs/BRANCH_DELETION_MANIFEST_2026-09-23.md": "Status:** HISTORICAL EVIDENCE RECORD",
        "docs/POSTGRES_NEON_AUDIT_2026-09-23.md": "Status:** HISTORICAL EVIDENCE RECORD",
    }
    for path, marker in required_status.items():
        checks.require(marker in read(path).splitlines()[0:8].__str__(), f"{path} has explicit {marker} banner")

    current_state = read("docs/SENTINEL_CURRENT_STATE.md")
    checks.require(not re.search(r"\b[0-9a-f]{40}\b", current_state), "current-state guide does not embed a mutable commit SHA")
    deployment = read("docs/DEPLOYMENT.md")
    checks.require(
        "current **pre-release/staging** database is hosted on Neon PostgreSQL" in deployment
        and "Supabase (managed PostgreSQL" not in deployment,
        "active deployment guide matches the Neon managed-database boundary",
    )
    tasks = read("docs/TASKS.md")
    checks.require(
        "REPOSITORY HYGIENE AUTHORIZED" in tasks
        and "remote deletion still Owner-only" not in tasks
        and "OWNER GATE:** branch deletion" not in tasks,
        "task board matches evidence-gated autonomous branch hygiene authorization",
    )

    branch_inventory = read("docs/BRANCH_INVENTORY.md")
    checks.require(
        "**Status:** ACTIVE" in branch_inventory
        and "CONTENT_SUPERSEDED" in branch_inventory
        and "MERGED_EXACT" in branch_inventory,
        "active branch inventory records evidence-gated cleanup classifications",
    )
    checks.require(
        "| UNIQUE_RECONCILE |" not in branch_inventory
        and "| UNKNOWN |" not in branch_inventory,
        "active branch inventory leaves no unresolved or unknown historical branch state",
    )
    checks.require(
        "BRANCH_HYGIENE deleted=40 already_absent=0" in branch_inventory
        and "Reviewed 2026-09-27 cleanup ledger" in branch_inventory
        and "fix/android-navigation-optical-polish-20260927" in branch_inventory
        and "feat/email-http-provider-fallback-rebased-20260927" in branch_inventory
        and "| `main` | ACTIVE |" in branch_inventory
        and "every push to protected `main`" in branch_inventory,
        "active branch inventory preserves prior cleanup evidence and the reviewed continuous-cleanup ledger",
    )
    historical_branch_manifest = read("docs/BRANCH_DELETION_MANIFEST_2026-09-23.md")
    checks.require(
        "HISTORICAL EVIDENCE RECORD" in historical_branch_manifest
        and "Owner-only irreversible gate" not in historical_branch_manifest,
        "dated branch manifest is historical evidence, not live deletion authority",
    )

    canonical = read("docs/AI_ORCHESTRATION_OPERATING_SYSTEM.md")
    workflow = read("docs/WORKFLOW_CONTRACT.md")
    orchestration = json.loads(read("automation/ai-orchestration.v1.json"))
    root_agents = read("AGENTS.md")
    checks.require(
        "**Status:** ACTIVE" in canonical
        and canonical.startswith("# SENTINEL — Engineering Orchestration OS\n")
        and "issue #377" in canonical,
        "GPT-controlled orchestration governance is canonical and transition-tracked",
    )
    checks.require(
        "sole technical coordinator and final integrator" in canonical,
        "Owner-facing assistant remains sole technical coordinator and final integrator",
    )
    checks.require(
        "Use a secondary agent/service only when" in canonical
        and "concrete expected benefit" in canonical,
        "canonical governance permits secondary agents only for measured bounded value",
    )
    checks.require(
        "One writer per logical change set" in canonical
        and "Integration is serialized" in canonical,
        "secondary-agent writes remain isolated and serially integrated",
    )
    checks.require(
        "Never expose production secrets" in canonical
        and "signing material" in canonical,
        "secondary-agent context excludes protected secrets and signing material",
    )
    checks.require(
        "After the required Owner integration decision, the responsible assistant may merge a PR into `main` only when:" in canonical
        and "exact PR HEAD SHA" in canonical
        and "required checks are identified" in canonical
        and "every required check completed successfully on that exact HEAD SHA" in canonical,
        "canonical governance retains Owner-decision and exact-SHA merge authority",
    )
    checks.require(
        "ROUTE" in workflow and "Secondary agents cannot merge protected main" in workflow,
        "workflow contract routes parallel lanes without delegating integration authority",
    )
    checks.require(
        orchestration.get("schema") == "sentinel.ai-orchestration.v1"
        and orchestration.get("status") == "ACTIVE",
        "machine-readable AI orchestration policy is active",
    )
    checks.require(
        orchestration.get("authority", {}).get("finalIntegrator") == "GPT/ChatGPT",
        "machine policy keeps one final integrator",
    )
    checks.require(
        orchestration.get("concurrency", {}).get("oneWriterPerMutableWorktree") is True
        and orchestration.get("concurrency", {}).get("serialIntegration") is True,
        "machine policy enforces one-writer and serial integration",
    )
    checks.require(
        orchestration.get("secondaryAgents", {}).get("externalModelFamilies", {}).get("productionSecrets") is False,
        "external model families cannot receive production secrets",
    )
    checks.require(
        "Context routing" in root_agents and "docs/AI_ORCHESTRATION_OPERATING_SYSTEM.md" in root_agents,
        "root AGENTS file is a compact context router",
    )
    project_instructions = read("docs/CHATGPT_PROJECT_INSTRUCTIONS.md")
    working_environment = read("docs/CHATGPT_WORKING_ENVIRONMENT.md")
    checks.require(
        "SENTINEL is run through **GPT-controlled orchestration**." in project_instructions,
        "ChatGPT Project instructions expose the current GPT-controlled mission",
    )
    checks.require(
        "Read root `AGENTS.md`" in project_instructions
        and "Do not preload all docs" in project_instructions,
        "ChatGPT Project context is routed rather than monolithic",
    )
    checks.require(
        "Use ChatGPT Work when the task needs" in project_instructions
        and "real browser visual acceptance" in project_instructions,
        "ChatGPT Project instructions define the browser/Work escalation boundary",
    )
    checks.require(
        "Generated conversation previews are not product evidence" in working_environment,
        "working-environment contract rejects generated preview files as authority",
    )
    checks.require(
        "Managed PostgreSQL: Neon" in working_environment
        and "Staging runtime: Render" in working_environment,
        "working-environment contract names canonical infrastructure control planes",
    )
    checks.require(
        "ChatGPT subscription usage and OpenAI API billing are separate" in working_environment
        and "Any paid API path needs a concrete need and cost guardrail" in working_environment,
        "working-environment contract separates ChatGPT usage from paid API orchestration",
    )
    staging_workflow = read(".github/workflows/staging-synthetic.yml")
    staging_smoke = read("scripts/staging_surface_smoke.py")
    checks.require(
        "Exact-SHA staging synthetic" in staging_workflow
        and "branches: [main]" in staging_workflow,
        "post-merge staging synthetic workflow is main-bound",
    )
    checks.require(
        "BRIDGE_EXACT_SHA_TIMEOUT" in staging_smoke
        and '_request("bridge-health")' in staging_smoke,
        "staging synthetic waits for exact deployed source identity",
    )
    checks.require(
        'value.add_argument("--bridge-url"' not in staging_smoke
        and 'value.add_argument("--core-url"' not in staging_smoke
        and 'value.add_argument("--web-url"' not in staging_smoke
        and 'value.add_argument("--site-url"' not in staging_smoke,
        "staging synthetic network destinations are literal and not caller-controlled",
    )
    checks.require(
        'value.add_argument("--output"' not in staging_smoke
        and '_OUTPUT_PATH = Path("artifacts/staging-synthetic.json")' in staging_smoke,
        "staging synthetic evidence path is literal and not caller-controlled",
    )
    checks.require(
        'Literal["bridge-health", "core-health", "web-health", "web-root", "web-login", "site-root", "site-robots"]' in staging_smoke
        and "NETWORK_DESTINATION_NOT_ALLOWLISTED" in staging_smoke,
        "staging synthetic network helper accepts only a closed destination allowlist",
    )
    checks.require(
        '"password": "SENTINEL-' not in staging_smoke
        and "hashlib.sha256" in staging_smoke,
        "staging synthetic contains no hard-coded credential-shaped password literal",
    )
    checks.require(
        "/api/session/login" in staging_smoke
        and 'payload.get("code") != "INVALID_CREDENTIALS"' in staging_smoke
        and "WEB_CORE_LOGIN_REQUEST_ID_MISMATCH" in staging_smoke
        and "SENTINEL_CORE_URL_NOT_CONFIGURED" not in staging_smoke,
        "staging synthetic proves Web-to-Core login through the canonical Core error envelope",
    )
    checks.require(
        "@example.invalid" in staging_smoke
        and "/v1/auth/register" not in staging_smoke,
        "staging synthetic avoids persistent account creation",
    )
    for scoped in (
        "app/AGENTS.md",
        "server/AGENTS.md",
        "web/AGENTS.md",
        "site/AGENTS.md",
        "launcher/AGENTS.md",
        "wow-addon/AGENTS.md",
    ):
        checks.require((ROOT / scoped).exists(), f"{scoped} scoped agent instructions exist")
    retired_docs = (
        "docs/GPT_ONLY_AUTONOMOUS_ENGINEERING_OS.md",
        "docs/AUTONOMOUS_ENGINEERING_CONTRACT.md",
        "docs/AUTONOMOUS_PERMISSIONS.md",
        "docs/OPERATING_PLAYBOOK.md",
        "docs/AI_ROLES.md",
        "docs/API_REFERENCE.md",
        "docs/PLATFORM_RC.md",
        "docs/PROJECT_STATE.md",
        "docs/SENTINEL_AUDIT_2026-09-23.md",
    )
    for retired in retired_docs:
        checks.require(not (ROOT / retired).exists(), f"{retired} is removed from the active working tree")
    checks.require("DOCUMENT_STATUS.md" in read("README.md") or (ROOT / "docs/DOCUMENT_STATUS.md").exists(), "document authority map exists")
    ux_contract = read("docs/USER_VISIBLE_ACCEPTANCE_CONTRACT.md")
    ux_state = json.loads(read("design/user-visible-acceptance.v1.json"))
    checks.require("**Status:** ACTIVE" in ux_contract and "Issue:** #375" in ux_contract, "Owner-visible UX acceptance contract is active and issue-bound")
    checks.require("A screenshot" in ux_contract and "cannot by itself satisfy" in ux_contract, "UX acceptance forbids screenshot-only readiness claims")
    checks.require(ux_state.get("schema") == "sentinel.user-visible-acceptance.v1", "machine-readable UX acceptance schema is canonical")
    checks.require(ux_state.get("ownerVisualAcceptanceRequired") is True, "Owner visual acceptance is required for user-facing readiness")
    checks.require(all(surface.get("ready") is False for surface in ux_state.get("surfaces", [])), "no currently unaccepted user-facing surface is marked ready")
    checks.require(ux_state.get("designReference", {}).get("productionParityClaimed") is False, "production does not claim parity with the in-progress design-lab pass")
    acceptance_section = tasks.split("## Canonical acceptance queue", 1)[-1].split("\n## ", 1)[0]
    acceptance_ids = re.findall(r"^- \[ \] \*\*#(\d+)\b", acceptance_section, re.M)
    checks.require(sorted(acceptance_ids) == sorted(('371', '314', '375', '277', '315', '316', '317')),
                   "task board retains every non-duplicated external acceptance gate independently of engineering work")
    provider_matrix = read("docs/PROVIDER_STATUS_MATRIX.md")
    checks.require(
        "**Status:** ACTIVE" in provider_matrix
        and "Stripe Billing" in provider_matrix
        and "Transactional email (Resend / Brevo HTTPS)" in provider_matrix
        and "Sentry Android" in provider_matrix
        and "PostHog operational telemetry" in provider_matrix
        and "Google federated auth" in provider_matrix
        and "Telegram federated auth" in provider_matrix
        and "VK federated auth" in provider_matrix
        and "STT provider boundary" in provider_matrix
        and "TTS provider boundary" in provider_matrix,
        "provider status matrix covers every required external provider boundary",
    )
    checks.require(
        "| PostHog operational telemetry | IMPLEMENTED | TESTED | STAGING-VERIFIED | STAGING-VERIFIED | STAGING-VERIFIED | ENVIRONMENT-UNVERIFIED | MISSING |" in provider_matrix
        and "Production delivery is `MISSING` **by design**" in provider_matrix,
        "provider matrix does not misstate production PostHog as an activated or merely credential-gated path",
    )
    platform = read("docs/PLATFORM_MODERNIZATION_2026Q3.md")
    checks.require(
        "| Navigation Compose | 2.10.2 |" in platform
        and "httpx2 2.13.1" in platform
        and "**TypeScript 7.0.2:**" in platform
        and "**SQLAlchemy 2.1.0:**" in platform
        and "**Next.js / eslint-config-next 16.4.2:**" in platform,
        "platform baseline records final upstream recheck and explicit RC compatibility holds",
    )
    checks.require((ROOT / "docs/REMOTE_BRANCH_CLEANUP_2026-09-12.md").exists(), "remote branch cleanup classification exists")


def check_engineering_blocks(checks: Checks) -> None:
    """Guard Owner-approved 2026-10-23 work taxonomy without enabling game actions."""
    m = json.loads(read("docs/engineering-blocks.v1.json"))
    routing = read("docs/ENGINEERING_BLOCKS.md")
    tasks = read("docs/TASKS.md")
    checks.require(
        m.get("schema") == "sentinel.engineering-blocks.v1"
        and m.get("status") == "ACTIVE"
        and m.get("ownerApprovedDate") == "2026-10-23",
        "Owner-approved A-I block manifest is current",
    )
    blocks = m.get("blocks", [])
    checks.require(
        len(blocks) == 9
        and [item.get("id") for item in blocks] == list("ABCDEFGHI")
        and len({item.get("slug") for item in blocks}) == 9
        and all(item.get("sections") and item.get("paths") for item in blocks),
        "A-I IDs, names, sections and source anchors are unique and complete",
    )
    checks.require(
        {item["id"] for item in blocks if item.get("type") == "platform"} == set("BCDE")
        and {item["id"] for item in blocks if item.get("type") == "shared"} == set("FGHI")
        and {item["id"] for item in blocks if item.get("type") == "governance"} == {"A"},
        "platform vs shared-service vs repository ownership is stable",
    )
    checks.require(
        all("**" + item["id"] + "**" in routing for item in blocks)
        and "ENGINEERING_BLOCKS.md" in read("AGENTS.md")
        and "Legacy Block B" in tasks
        and "Legacy Block D" in tasks,
        "canonical human routing and historical task terminology are aligned",
    )
    automation = m.get("gameAutomation", {})
    checks.require(
        automation.get("ownerProductDirectionApproved") is True
        and automation.get("androidPlanned") is True
        and automation.get("wowWindowsPlanned") is True
        and automation.get("defaultEnabled") is False
        and automation.get("currentExecutionState") == "AUTOMATIC_EXECUTION_DISABLED"
        and automation.get("noAntiCheatEvasion") is True
        and {"verified_exact_environment", "lawful_operator_permission",
             "explicit_consent_and_entitlement", "bounded_policy_action_gateway",
             "stop_override_revocation", "verified_outcome"}.issubset(
                 set(automation.get("runtimeRequires", []))
             ),
        "game automation remains disabled and exact-environment/consent/policy gated",
    )
    design = m.get("designStudy", {})
    checks.require(
        len(design.get("proposals", [])) == 5
        and design.get("ownerSelection") == "PENDING"
        and m.get("selectedFutureDesign") is None
        and m.get("currentDesignAuthority") == "design/sentinel-design-system.v3.json",
        "five design proposals cannot replace the active v3 without Owner approval",
    )
    checks.require(
        m.get("releaseScope") == "UNCHANGED"
        and "RELEASE_GATES.md" in read("docs/DOCUMENT_STATUS.md")
        and "publication" in routing
        and "A–I" in read("docs/DOCUMENT_STATUS.md"),
        "new routing does not silently change release scope and authority",
    )



def check_h_design_studies(checks: Checks) -> None:
    """H mockups are bilingual, comparable and never a production design selection."""
    study = json.loads(read("design/h-design-studies.v1.json"))
    spec = read("docs/DESIGN_STUDIES_H_2026-10-24.md")
    active = json.loads(read("design/sentinel-design-system.v3.json"))
    routing = json.loads(read("docs/engineering-blocks.v1.json"))
    checks.require(
        study.get("schema") == "sentinel.design-studies.h.v1"
        and study.get("status") == "OWNER_REVIEW_PENDING",
        "H design study is non-binding and awaits Owner selection",
    )
    figma = study.get("figma", {})
    checks.require(
        figma.get("fileKey") == "BdF9XW7eYmZrOkdnnH98Jc"
        and figma.get("url") == "https://www.figma.com/design/BdF9XW7eYmZrOkdnnH98Jc"
        and set(figma.get("pages", {})) == {"RU", "EN"}
        and len(figma.get("scenarioTypes", [])) == 4
        and figma.get("totalEditableScreens") == 40,
        "H Figma registry binds five RU and five EN four-platform studies",
    )
    proposals = study.get("proposals", [])
    checks.require(
        [item.get("id") for item in proposals] == [f"H{i:02}" for i in range(1, 6)]
        and len({item.get("name") for item in proposals}) == 5
        and all(
            isinstance(item.get("figma"), dict)
            and all(re.fullmatch(r"\d+:\d+", item["figma"].get(locale, "")) for locale in ("ru", "en"))
            for item in proposals
        ),
        "H concept identities and editable frame references are complete and stable",
    )
    checks.require(
        len({item["figma"]["ru"] for item in proposals}) == 5
        and len({item["figma"]["en"] for item in proposals}) == 5,
        "H comparative designs have distinct paired localized frames",
    )
    checks.require(
        active.get("status") == "ACTIVE"
        and active.get("schema") == "sentinel.design-system.v3"
        and study.get("designDecision", {}).get("ownerSelectedId") is None
        and study.get("designDecision", {}).get("productionAdopted") is False
        and study.get("activeDesignContract") == "design/sentinel-design-system.v3.json"
        and routing.get("designStudy", {}).get("ownerSelection") == "PENDING",
        "active production v3 cannot be replaced by unaccepted Figma studies",
    )
    sample = proposals[0].get("colors", {}) if proposals else {}
    palette = active.get("colors", {}).get("dark", {})
    pairs = (
        ("bg", "background"), ("surface", "surface"), ("raised", "raised"),
        ("text", "text"), ("muted", "muted"), ("accent", "primary"),
        ("signal", "signal"), ("warning", "warning"),
    )
    checks.require(
        all(sample.get(name) == palette.get(source) for name, source in pairs),
        "H01 first candidate preserves exact canonical v3 dark color tokens",
    )

    def luminance(value: str) -> float:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise ValueError("color is not 24-bit hex")
        channels = [int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in channels]
        return sum(c * w for c, w in zip(linear, (0.2126, 0.7152, 0.0722)))

    required_contrasts = {
        "textOnBackground": ("text", "bg"),
        "mutedOnSurface": ("muted", "surface"),
        "accentOnBackground": ("accent", "bg"),
        "signalOnSurface": ("signal", "surface"),
        "warningOnRaised": ("warning", "raised"),
    }
    for item in proposals:
        c = item["colors"]
        checks.require(
            all(
                abs(
                    (max(luminance(c[a]), luminance(c[b])) + 0.05)
                    / (min(luminance(c[a]), luminance(c[b])) + 0.05)
                    - item.get("tokenContrast", {}).get(label, -100)
                ) <= 0.011
                and item.get("tokenContrast", {}).get(label, 0) >= 4.5
                for label, (a, b) in required_contrasts.items()
            ),
            f"{item['id']} five measured accessible token pairs meet 4.5:1",
        )
    checks.require(
        study.get("safety", {}).get("automaticGameExecutionEnabled") is False
        and study.get("safety", {}).get("operatorAndConsentGatesUnchanged") is True
        and study.get("safety", {}).get("releaseProfileUnchanged") is True
        and study.get("safety", {}).get("studyIsNotRuntimeAcceptance") is True
        and "40 editable" in spec
        and "Owner" in spec
        and "DRAFT_FOR_OWNER_REVIEW" in spec,
        "H visual studies do not expand game authority or claim release acceptance",
    )



def check_h_deep_design_program(checks: Checks) -> None:
    """An Owner-approved H1-H11 design program is not a production style selection."""
    program = json.loads(read("design/h-design-program.v2.json"))
    registry = json.loads(read("docs/engineering-blocks.v1.json"))
    design = read("docs/DESIGN_PROGRAM_H_V2.md")
    active = json.loads(read("design/sentinel-design-system.v3.json"))
    h = next((x for x in registry.get("blocks", []) if x.get("id") == "H"), {})
    expected_sections = [
        "H1_BRAND_CORE", "H2_ICONOGRAPHY", "H3_FOUNDATIONS", "H4_COMPONENTS",
        "H5_MOTION_NAVIGATION", "H6_ANDROID", "H7_WINDOWS_LAUNCHER_OVERLAY",
        "H8_WEB_CONTROL", "H9_PUBLIC_WEBSITE", "H10_ILLUSTRATION_ASSETS",
        "H11_ACCESSIBILITY_CONSISTENCY",
    ]
    checks.require(
        program.get("schema") == "sentinel.design-program.h.v2"
        and program.get("status") == "ACTIVE_OWNER_APPROVED_PROGRAM_DESIGN_UNSELECTED"
        and program.get("approvedOn") == "2026-10-24"
        and h.get("sections") == expected_sections
        and [p.get("id") for p in program.get("workstreams", [])] == [f"H{i}" for i in range(1, 12)]
        and all(p.get("deliverables") for p in program.get("workstreams", [])),
        "Owner H1-H11 program and current block registry agree",
    )
    routes = program.get("routes", {})
    checks.require(
        all(len(routes.get(surface, [])) >= 13 for surface in ("android", "windows", "webControl", "publicSite"))
        and len(set(routes.get("publicSite", []))) == len(routes.get("publicSite", []))
        and {"/", "/features", "/games", "/how-it-works", "/security", "/faq",
             "/support", "/about", "/download", "/legal"}.issubset(set(routes.get("publicSite", [])))
        and "distinct URLs" in design
        and "multi-page" not in design.split("## Architecture and real-page requirement")[0],
        "H9 enforces separate public-site route design rather than flat scroll mockups",
    )
    selection = program.get("designSelection", {})
    legacy = selection.get("legacyShieldRadarS", {})
    checks.require(
        selection.get("selectedId") is None
        and selection.get("selectionState") == "PENDING"
        and selection.get("paletteDecision") == "DEFERRED"
        and selection.get("productionAuthority") == "design/sentinel-design-system.v3.json"
        and legacy.get("productionAsset") == "KEEP_UNTIL_OWNER_ACCEPTS_VERIFIED_REPLACEMENT"
        and active.get("status") == "ACTIVE"
        and registry.get("designStudy", {}).get("ownerSelection") == "PENDING"
        and registry.get("designStudy", {}).get("paletteSelectionDeferred") is True,
        "brand creative reset cannot silently replace or remove active v3",
    )
    safety = program.get("invariants", {})
    checks.require(
        safety.get("automationEnabled") is False
        and safety.get("gameActionsRequireExactPermittedEnvironment") is True
        and safety.get("operatorPermissionRequired") is True
        and safety.get("noAntiCheatEvasion") is True
        and safety.get("noProductionDesignSwapWithoutOwner") is True
        and safety.get("noReleaseSigningOrDeploymentWithoutOwner") is True
        and safety.get("designMustBeEditable") is True,
        "new visual studies do not change game authority, design acceptance or release gates",
    )
    states = set(program.get("requiredInteractiveStates", []))
    checks.require(
        {"focus-visible", "loading", "progress", "skeleton", "empty", "offline",
         "stale", "unknown", "unavailable", "denied", "revoked", "stopped"}.issubset(states)
        and len(program.get("requiredFlows", [])) >= 7
        and program.get("existingStudies", {}).get("ruEnEditableScreens") == 40
        and all("H" + str(i) in design for i in range(1, 12)),
        "H deep design covers navigable product journeys and honest state components",
    )


def main() -> int:
    checks = Checks()
    check_actions(checks)
    check_workflow_boundaries(checks)
    check_web(checks)
    check_versions(checks)
    check_governance(checks)
    check_engineering_blocks(checks)
    check_h_design_studies(checks)
    check_h_deep_design_program(checks)
    print(f"\nPOLICY_PASSED={checks.passes} POLICY_FAILED={len(checks.failures)}")
    if checks.failures:
        print("Repository policy violations:")
        for failure in checks.failures:
            print(f"- {failure}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

