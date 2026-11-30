"""Wan adapter: bound logical requests and one durable inference intent.

Only this module may handle credentials/network. No provider POST retry or
implicit generation. Catalogue/host assets are trusted release inputs, not Plans.
"""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"
PARAMETERS = ("resolution", "ratio", "duration", "audio", "prompt_extend", "watermark", "seed")
WAN_FIELDS = set(PARAMETERS) | {"region", "workspace_id", "api_key_env",
    "inference_base_url", "upload_base_url", "endpoint_profile", "model", "account_id"}
SECRET_FIELDS = {"api_key", "token", "authorization", "password", "signature", "policy",
                 "access_key", "secret", "signed_url"}


def _fail(code, message, exit_code=2, details=None):
    from video_object_edit.contracts import VideoEditError
    raise VideoEditError(code, message, exit_code=exit_code, details=details) from None


def _nonsecret(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if str(key).lower() in SECRET_FIELDS:
                _fail("CONFIG_INVALID", "Secret or authentication fields are not accepted.")
            _nonsecret(value)
    elif isinstance(data, list):
        for value in data:
            _nonsecret(value)
    elif isinstance(data, str) and re.search(r"(?i)(?:https?://|oss://|bearer\s|\bsk-[A-Za-z0-9])", data):
        # Endpoints are validated separately, not by this data guard.
        _fail("CONFIG_INVALID", "URLs or credential-like text are not accepted in generation instructions.")


def _url(url, hosts, *, path=None, query=False):
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname in hosts
                 and parsed.port in (None, 443) and not parsed.username
                 and not parsed.password and not parsed.fragment
                 and (query or not parsed.query)
                 and (path is None or parsed.path.rstrip("/") == path)
                 and "\\" not in url and not re.search(r"[\x00-\x20]", url)
                 and not re.search(r"(?i)%2e|%2f|%5c", parsed.path)
                 and ".." not in parsed.path.split("/"))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        _fail("ENDPOINT_NOT_VERIFIED", "HTTPS endpoint or exact host/path is not verified.", 3)
    return parsed


def _endpoint(config, capabilities):
    wan = config["wan"]
    pair = capabilities.get("endpoints", {}).get(wan.get("region"))
    if not pair or not pair.get("policy_host"):
        _fail("ENDPOINT_NOT_VERIFIED", "No verified region/upload endpoint pair.", 3)
    workspace = wan.get("workspace_id", "")
    if wan.get("endpoint_profile") == "workspace":
        if not isinstance(workspace, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", workspace):
            _fail("ENDPOINT_NOT_VERIFIED", "An explicit valid workspace ID is required.", 3)
        host = pair["workspace_host"].format(workspace_id=workspace)
    elif wan.get("endpoint_profile") == "legacy" and pair.get("legacy_host"):
        host = pair["legacy_host"]
    else:
        _fail("ENDPOINT_NOT_VERIFIED", "Endpoint profile is not verified for this region.", 3)
    _url(wan.get("inference_base_url", ""), {host}, path=pair["base_path"])
    _url(wan.get("upload_base_url", ""), {pair["policy_host"]}, path=pair["base_path"])
    return pair


def _seconds(asset):
    value = asset.get("metadata", {}).get("duration")
    if isinstance(value, dict) and {"numerator", "denominator"} <= value.keys():
        value = value["numerator"] / value["denominator"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _fail("ASSET_INVALID", "Source duration must be verified before generation.")
    return value


def _generation_capability(config, capabilities):
    if not isinstance(config, dict) or set(config) - {"schema_version", "wan", "audio", "credential_ref", "capability_version"}:
        _fail("CONFIG_INVALID", "Unknown effective configuration fields.")
    wan = config.get("wan", {})
    if (not isinstance(wan, dict) or set(wan) - WAN_FIELDS
            or WAN_FIELDS - {"account_id"} - set(wan)):
        _fail("CONFIG_INVALID", "Missing or unknown Wan configuration fields.")
    _credential_ref(config)
    _endpoint(config, capabilities)
    if not isinstance(wan["api_key_env"], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", wan["api_key_env"]):
        _fail("CONFIG_INVALID", "Credential reference must name an environment variable.")
    cap = capabilities.get("models", {}).get(wan["model"], {}).get(wan["region"])
    if not cap or wan["resolution"] not in cap["allowed_resolutions"]:
        _fail("MODEL_NOT_SUPPORTED", "Model/resolution is not in the verified capability matrix.", 3)
    if wan["ratio"] not in capabilities["allowed_ratios"]:
        _fail("CONFIG_INVALID", "Unsupported aspect ratio.")
    if any(type(wan[field]) is not bool for field in ("audio", "prompt_extend", "watermark")):
        _fail("CONFIG_INVALID", "Boolean parameters require actual booleans.")
    if type(wan["seed"]) is not int or not -1 <= wan["seed"] <= 2147483647:
        _fail("CONFIG_INVALID", "Seed is outside the supported integer range.")
    return cap


_MIN_INPUT_SECONDS = 1


def _check_output_duration(output, cap, input_seconds):
    if type(output) is not int or (output != -1 and not 2 <= output <= min(30, cap["max_total_seconds"]) - input_seconds):
        _fail("CONFIG_INVALID", "Input plus output exceeds the duration limit.")


def compile_request(config, plan, assets, capabilities):
    """Compile only allowlisted fields; asset:// references are resolved in memory."""
    cap = _generation_capability(config, capabilities)
    wan = config["wan"]
    _nonsecret(plan)
    source, reference = assets.get("source"), assets.get("reference")
    if not source or not reference or source.get("kind") != "video" or reference.get("kind") != "image":
        _fail("ASSET_INVALID", "Exactly one registered source video and product image are required.")
    duration = _seconds(source)
    if not _MIN_INPUT_SECONDS <= duration <= min(15, cap["max_input_seconds"]):
        _fail("ASSET_INVALID", "Reference video is outside the input duration limit.")
    _check_output_duration(wan["duration"], cap, duration)
    from video_object_edit.contracts import VideoEditError, validate_frozen_plan
    try:
        validate_frozen_plan(plan)
    except VideoEditError as error:
        _fail("PLAN_INVALID", error.message, error.exit_code)
    if plan.get("source_hash") != source.get("sha256"):
        _fail("ASSET_CHANGED", "Plan source fingerprint does not match the registered asset.")
    reference_binding = plan["reference"]
    reference_id = reference_binding.get("asset_id") if isinstance(reference_binding, dict) else reference_binding
    if reference_id != reference.get("id") or (isinstance(reference_binding, dict) and reference_binding.get("sha256") not in (None, reference["sha256"])):
        _fail("ASSET_CHANGED", "Plan reference does not match the confirmed product asset.", 3)
    prompt = plan.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 20000:
        _fail("PLAN_INVALID", "An explicit nonempty prompt of at most 20000 characters is required.")
    return {"model": wan["model"], "input": {"prompt": prompt, "media": [
        {"type": "reference_video", "url": "asset://source"},
        {"type": "reference_image", "url": "asset://reference"}]},
        "parameters": {field: copy.deepcopy(wan[field]) for field in PARAMETERS}}


# Persistence uses the frozen sibling state API; paths never come from a URL.
import datetime as dt
import hashlib
import os


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _date(value):
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        if not isinstance(parsed, dt.datetime) or parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(dt.timezone.utc)
    except (TypeError, ValueError):
        _fail("CONFIG_INVALID", "A timezone-aware expiry is required.")


def _stamp(value):
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _path(task, relative):
    # Intentionally differs from media._local/_inside: tasks live at canonical real paths (state walks O_NOFOLLOW from /).
    root = Path(task)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        _fail("PATH_INVALID", "An absolute private task directory is required.")
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        _fail("PATH_INVALID", "Task path escapes are forbidden.")
    current = root
    for part in rel.parts:
        current /= part
        if current.is_symlink():
            _fail("PATH_INVALID", "Task symlinks are forbidden.")
    return current


def _read(task, relative, default=None):
    from video_object_edit.storage.state import read_json
    if default is not None and not _path(task, relative).exists():
        return copy.deepcopy(default)
    return read_json(task, relative)


def _write(task, relative, value, *, create_only=False):
    from video_object_edit.storage.state import atomic_json
    _path(task, relative)
    atomic_json(task, relative, value, create_only=create_only)


def _hash(value):
    from video_object_edit.storage.state import fingerprint
    return fingerprint(value)


def _catalogue(name):
    if name != "model-capabilities.json":
        _fail("CONFIG_INVALID", "Unknown catalogue asset.")
    return json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))


def _asset_hash(task, asset):
    path = _path(task, asset["path"])
    if not path.is_file():
        _fail("ASSET_INVALID", "Registered asset is missing.")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != asset.get("sha256"):
        _fail("ASSET_CHANGED", "Registered media fingerprint changed.", 3)
    return digest


def _inputs(task):
    manifest = _read(task, "manifest.json")
    if manifest.get("generation_origin") != "generated":
        _fail("GENERATION_NOT_APPLICABLE", "Imported tasks cannot submit a generation.", 3)
    cfg = _read(task, "config.snapshot.json")
    index = _read(task, "state.json", {})
    pp = _read(task, index.get("plan_ref", "plans/v1.json"))
    if index.get("plan_hash") != _hash(pp):
        _fail("PLAN_INVALID", "Published plan fingerprint changed.")
    aa = manifest["assets"]
    for key in ("source", "reference"):
        if key not in aa:
            _fail("ASSET_INVALID", "Source and confirmed product assets are required.")
        _asset_hash(task, aa[key])
    caps = _catalogue("model-capabilities.json")
    request = compile_request(cfg, pp, aa, caps)
    effective = {key: value for key, value in cfg.items() if key != "credential_ref"}
    effective.update(credential_ref=_credential_ref(cfg), credential_declaration=cfg.get("credential_ref"))
    bindings = {"assets": {key: aa[key] for key in ("source", "reference")},
                "plan": pp, "config": effective, "capabilities_hash": _hash(caps),
                "request_hash": _hash(request)}
    return manifest, cfg, caps, request, bindings


def _mode(task):
    context = _read(task, "plan.context.json", {})
    return context.get("mode") if isinstance(context, dict) else None


def _credential_ref(config):
    """Freeze the public declaration, never infer identity from a key or env name."""
    from video_object_edit.contracts import non_secret
    wan = config["wan"]
    ref = config.get("credential_ref")
    if ref is not None and (not isinstance(ref, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ref)
            or re.fullmatch(r"[0-9a-fA-F]{64}", ref)):
        _fail("CONFIG_INVALID", "Credential reference must be an environment name, never a value, hash or dictionary.")
    account = wan.get("account_id", "")
    if not isinstance(account, str):
        _fail("CONFIG_INVALID", "Account declaration must be a public string.")
    non_secret(account)
    return {"env": wan["api_key_env"], "account_id": account or None,
            "workspace_id": wan["workspace_id"], "region": wan["region"]}


def validate_configuration(config, capabilities):
    """Preflight the published catalogue and selection without a task or provider call."""
    if not isinstance(capabilities, dict) or capabilities.get("schema_version") != "wan-capabilities/1.0":
        _fail("CONFIG_INVALID", "Expected the wan-capabilities/1.0 catalogue schema.")
    version = capabilities.get("version")
    try:
        valid = isinstance(version, str) and dt.date.fromisoformat(version).isoformat() == version
    except ValueError:
        valid = False
    if not valid:
        _fail("CONFIG_INVALID", "The wan-capabilities/1.0 catalogue version must be a YYYY-MM-DD date.")
    cap = _generation_capability(config, capabilities)
    # Reject choices that cannot work even for the shortest supported input.
    _check_output_duration(config["wan"]["duration"], cap, _MIN_INPUT_SECONDS)


def _ensure_not_submitted(task):
    if any(_path(task, name).exists() for name in ("generation-intent.json", "submission.json")):
        _fail("ALREADY_SUBMITTED", "A durable intent exists. Query or reconcile, never submit again.", 3)


def _freeze_request(task, manifest, request, bindings, now, *, create=True):
    request_exists = _path(task, "request.json").exists()
    binding_exists = _path(task, "request-binding.json").exists()
    request_hash, bindings_hash = _hash(request), _hash(bindings)
    if request_exists or binding_exists or not create:
        if not (request_exists and binding_exists):
            _fail("REQUEST_CHANGED", "Frozen request or binding record is missing; do not reset it.", 3)
        frozen = _read(task, "request-binding.json")
        if (frozen.get("schema_version") != "wan-request-binding/1.0"
            or frozen.get("task_id") != manifest["task_id"]
            or frozen.get("request_hash") != request_hash
            or frozen.get("bindings_hash") != bindings_hash
            or _hash(frozen.get("bindings")) != bindings_hash
            or _hash(_read(task, "request.json")) != request_hash):
            _fail("REQUEST_CHANGED", "Bound media, plan, configuration, catalogue or logical request changed.", 3)
        _date(frozen.get("created_at"))
        return frozen
    frozen = {"schema_version": "wan-request-binding/1.0", "task_id": manifest["task_id"],
              "created_at": _stamp(now), "bindings": bindings,
              "bindings_hash": bindings_hash, "request_hash": request_hash}
    _write(task, "request.json", request, create_only=True)
    _write(task, "request-binding.json", frozen, create_only=True)
    return frozen


def verify_frozen_request(task):
    """Read-only recheck of an existing frozen request/binding pair; never creates records."""
    manifest, _cfg, _caps, request, bindings = _inputs(task)
    return _freeze_request(task, manifest, request, bindings, _now(), create=False)


def freeze_request(task):
    """Freeze the logical request and bindings only: no credential, probe, upload or network."""
    from video_object_edit.storage.state import locked
    with locked(task):
        if _mode(task) != "GENERATE":
            _fail("MODE_NOT_GENERATE", "Only GENERATE tasks may freeze a generation request.", 3)
        _ensure_not_submitted(task)
        if not _path(task, 'request.json').exists() and not _path(task, 'request-binding.json').exists():
            from video_object_edit.engine.configuration import validated_config_from_dict, verify_config_source
            if not _path(task, 'generation-config.json').exists():
                _fail('CONFIG_PREFLIGHT_REQUIRED', '首次冻结需要已验证的生成配置绑定。', 3)
            validated = validated_config_from_dict(_read(task, 'generation-config.json'))
            if _hash(_read(task, 'config.snapshot.json')) != validated.fingerprint:
                _fail('CONFIG_SNAPSHOT_MISMATCH', '冻结配置与预检快照不一致。', 3)
            verify_config_source(validated)
        manifest, cfg, caps, request, bindings = _inputs(task)
        now = _now()
        frozen = _freeze_request(task, manifest, request, bindings, now)
    return {"task_id": manifest["task_id"], "request_hash": frozen["request_hash"],
            "bindings_hash": frozen["bindings_hash"]}


import logging
import time
import uuid

# Injectable clock: tests substitute these instead of patching the global time module.
_monotonic = time.monotonic
_sleep = time.sleep
DOWNLOAD_MAX_BYTES = 100 * 1024 * 1024


class _NoHTTPDetails(logging.Filter):
    def filter(self, record):
        # HTTP libraries can print signed query strings even on success.
        return False


def _client():
    import httpx
    for name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11",
                 "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _NoHTTPDetails) for f in logger.filters):
            logger.addFilter(_NoHTTPDetails())
    return httpx.Client(verify=True, trust_env=False, follow_redirects=False,
                        transport=httpx.HTTPTransport(verify=True, retries=0), timeout=60)


def _contains_key(value, key):
    if isinstance(value, dict):
        return any(_contains_key(item, key) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_key(item, key) for item in value)
    return isinstance(value, str) and key in value


def _key(ref):
    env = ref.get("env") if isinstance(ref, dict) else None
    if not isinstance(env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        _fail("CONFIG_INVALID", "Frozen credential environment reference is invalid.")
    value = os.environ.get(env)
    if not value or re.search(r"[\x00-\x20\x7f]", value):
        _fail("MISSING_API_KEY", "Configure the declared API-key variable in the actual Qoder execution environment; do not paste it into chat.", 3)
    return value


def _json(response, code):
    if response.status_code != 200 or len(response.content) > 1024 * 1024:
        _fail(code, "Provider response was unsuccessful or oversized.", 4)
    result = response.json()
    if not isinstance(result, dict):
        _fail(code, "Provider response is not a JSON object.", 4)
    return result


def _provider_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}", value) is not None


def _probe_asset(task, asset):
    from video_object_edit.media.media import probe
    probe(str(_path(task, asset["path"])), kind="video" if asset["kind"] == "video" else "image",
          mode="generate")


def _trusted_upload_host(pair, host):
    # Only the authenticated response of the frozen exact policy endpoint may name
    # the bucket; the canonical hostname is a per-request in-memory allowlist.
    try:
        hostname = urlsplit(host).hostname
    except ValueError:
        hostname = None
    if not hostname:
        _fail("ENDPOINT_NOT_VERIFIED", "Upload policy returned no usable HTTPS host.", 3)
    hostname = hostname.lower()
    label, _, domain = hostname.partition(".")
    audited = domain in {str(item).lower() for item in pair.get("upload_service_domains", ())}
    exact = {str(item).lower() for item in pair.get("upload_hosts", ())}
    if (re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", label) is None
        or not audited or (exact and hostname not in exact)):
        _fail("ENDPOINT_NOT_VERIFIED", "Upload host is not a valid bucket on an audited OSS service domain of this profile.", 3)
    _url(host, {hostname}, path="")  # HTTPS, no userinfo/query/fragment/abnormal port.
    return "https://" + hostname


def _upload(client, task, asset, cfg, pair, key):
    wan = cfg["wan"]
    policy_url = wan["upload_base_url"].rstrip("/") + "/uploads"
    _url(policy_url, {pair["policy_host"]}, path=pair["base_path"] + "/uploads")
    response = client.get(policy_url, headers={"Authorization": "Bearer " + key},
                          params={"action": "getPolicy", "model": wan["model"]}, timeout=60)
    data = _json(response, "UPLOAD_FAILED")["data"]
    if _contains_key(data, key):
        _fail("UPLOAD_FAILED", "Credential reflection in the upload policy was rejected.", 4)
    host = _trusted_upload_host(pair, data["upload_host"])
    valid_until = _monotonic() + float(data["expire_in_seconds"])
    directory = data["upload_dir"]
    if (data.get("x_oss_object_acl") != "private" or data.get("x_oss_forbid_overwrite") != "true"
        or not isinstance(directory, str) or not directory.startswith("dashscope-instant/")
        or not re.fullmatch(r"[A-Za-z0-9_/-]+", directory) or ".." in directory.split("/")
        or not 0 < float(data["expire_in_seconds"]) <= 3600):
        _fail("UPLOAD_FAILED", "Upload policy is not a private, unexpired temporary policy.", 4)
    path = _path(task, asset["path"])
    limit = min(100 if asset["kind"] == "video" else 20, float(data["max_file_size_mb"])) * 1024 * 1024
    if not 0 < path.stat().st_size <= limit:
        _fail("UPLOAD_FAILED", "Media exceeds the policy or plugin size limit.", 4)
    suffix = path.suffix.lower()
    if suffix not in ({".mp4"} if asset["kind"] == "video" else {".jpg", ".jpeg", ".png"}):
        _fail("ASSET_INVALID", "Upload media file type is unsupported.")
    # Unique names avoid partial-upload retry colliding with forbid-overwrite.
    object_key = directory.rstrip("/") + "/" + uuid.uuid4().hex + suffix
    fields = {"OSSAccessKeyId": (None, data["oss_access_key_id"]),
              "Signature": (None, data["signature"]), "policy": (None, data["policy"]),
              "x-oss-object-acl": (None, "private"), "x-oss-forbid-overwrite": (None, "true"),
              "key": (None, object_key), "success_action_status": (None, "200")}
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != asset["sha256"]:
            _fail("ASSET_CHANGED", "Media changed before upload.", 3)
        stream.seek(0)
        if _monotonic() >= valid_until:
            _fail("UPLOAD_FAILED", "Upload policy expired before transfer.", 4)
        fields["file"] = (object_key.rsplit("/", 1)[1], stream)
        client.cookies.clear()
        response = client.post(host, files=fields, timeout=180)
        if response.status_code != 200:  # Never follow/replay any POST redirect.
            _fail("UPLOAD_FAILED", "Temporary media upload failed; no inference was submitted.", 4)
    return "oss://" + object_key


def submit(task):
    """Upload may be retried; the inference POST may never be replayed."""
    from video_object_edit.storage.state import locked
    with locked(task):
        if _mode(task) != "GENERATE":
            _fail("MODE_NOT_GENERATE", "Only GENERATE tasks may submit a generation.", 3)
        _ensure_not_submitted(task)
        manifest, cfg, caps, request, bindings = _inputs(task)
        from video_object_edit.engine.configuration import validated_config_from_dict
        record_path = _path(task, 'generation-config.json')
        if not record_path.exists():
            _fail('CONFIG_PREFLIGHT_REQUIRED', '提交需要已验证的生成配置绑定。', 3)
        validated = validated_config_from_dict(_read(task, 'generation-config.json'))
        if _hash(cfg) != validated.fingerprint:
            _fail('CONFIG_SNAPSHOT_MISMATCH', '提交配置与预检快照不一致。', 3)
        now = _now()
        frozen = _freeze_request(task, manifest, request, bindings, now)
        pair = _endpoint(cfg, caps)
        ref = _credential_ref(cfg)
        from video_object_edit.contracts import VideoEditError
        try:
            key = _key(ref)
        except VideoEditError as error:
            if error.code == "MISSING_API_KEY":
                _fail(error.code, error.message, error.exit_code, {"submit_stage": "preflight"})
            raise
        if not pair.get("upload_hosts") and not pair.get("upload_service_domains"):
            _fail("ENDPOINT_NOT_VERIFIED", "Region lacks a trusted upload host source: no vendor-verified exact host and no audited OSS service domain; never infer one.", 3)
    for name in ("source", "reference"):
        _probe_asset(task, manifest["assets"][name])

    def check_binding():
        # Caller holds the task lock. Compare logical requests, never OSS wire URLs.
        current = verify_frozen_request(task)
        if current != frozen:
            _fail("REQUEST_CHANGED", "Submission binding changed; no inference was submitted. Completed uploads are not undone.", 3)

    intent_started = False
    try:
        with _client() as client:
            wire = copy.deepcopy(request)
            for media, name in zip(wire["input"]["media"], ("source", "reference")):
                with locked(task):
                    _ensure_not_submitted(task)
                    check_binding()
                media["url"] = _upload(client, task, manifest["assets"][name], cfg, pair, key)
            with locked(task):
                _ensure_not_submitted(task)
                check_binding()
                intent = {"schema_version": "wan-generation-intent/1.0", "status": "SUBMITTING",
                          "request_hash": frozen["request_hash"], "bindings_hash": frozen["bindings_hash"],
                          "created_at": _stamp(_now()), "credential_ref": ref,
                          "wan": copy.deepcopy(cfg["wan"]), "network": copy.deepcopy(pair),
                          "provider_task_id": None, "actual_bill": "UNKNOWN"}
                submission = {**intent, "schema_version": "wan-submission/1.0"}
                intent_started = True
                try:
                    _write(task, "generation-intent.json", intent, create_only=True)
                    _write(task, "submission.json", submission, create_only=True)
                except Exception:
                    _fail("SUBMISSION_UNKNOWN", "Intent persistence is uncertain. Never treat a storage failure as permission to generate again.", 5)
            # No lock across HTTP. Other processes are excluded by the permanent intent.
            try:
                url = cfg["wan"]["inference_base_url"].rstrip("/") + "/services/aigc/video-generation/video-synthesis"
                _url(url, {urlsplit(cfg["wan"]["inference_base_url"]).hostname},
                     path=pair["base_path"] + "/services/aigc/video-generation/video-synthesis")
                body = _json(client.post(url, json=wire, timeout=120, headers={
                    "Authorization": "Bearer " + key, "X-DashScope-Async": "enable",
                    "X-DashScope-OssResourceResolve": "enable"}), "SUBMISSION_UNKNOWN")
                if _contains_key(body, key):
                    _fail("SUBMISSION_UNKNOWN", "Credential reflection in the provider response was rejected.", 5)
                provider = body.get("output", {}).get("task_id")
                if not _provider_id(provider):
                    _fail("SUBMISSION_UNKNOWN", "No verifiable task ID returned; do not resubmit.", 5)
                submission.update(status="SUBMITTED", provider_task_id=provider)
                with locked(task):
                    _write(task, "submission.json", submission)
                _phase(task, "SUBMITTED", "PENDING")
                return {"task_id": manifest["task_id"], "phase": "SUBMITTED", "provider_task_id": provider,
                        "request_hash": frozen["request_hash"], "bindings_hash": frozen["bindings_hash"],
                        "actual_bill": "UNKNOWN"}
            except Exception:
                _fail("SUBMISSION_UNKNOWN", "Inference response or task-ID persistence is uncertain. Durable intent retained; never retry generation.", 5)
    except Exception as error:
        from video_object_edit.contracts import VideoEditError
        if intent_started:
            _fail("SUBMISSION_UNKNOWN", "Submission or client cleanup is uncertain. Durable intent retained; never retry generation.", 5)
        if isinstance(error, VideoEditError):
            raise
        _fail("UPLOAD_FAILED", "Upload did not complete. Retry uploads only; no inference retry is permitted.", 4)


import tempfile
from urllib.parse import urljoin

def _phase(task, phase, provider_status=None):
    from video_object_edit.storage.state import locked
    with locked(task):
        data = _read(task, "state.json", {})
        data["phase"] = phase
        if provider_status is not None:
            data["provider_status"] = provider_status
        _write(task, "state.json", data)


def _trusted_submission(submission):
    # A task JSON cannot expand the release's trusted network boundary.
    pair = _endpoint({"wan": submission["wan"]}, _catalogue("model-capabilities.json"))
    ref = submission["credential_ref"]
    if (ref.get("env") != submission["wan"]["api_key_env"]
        or ref.get("region") != submission["wan"]["region"]
        or ref.get("workspace_id") != submission["wan"]["workspace_id"]
        or submission["network"].get("base_path") != pair["base_path"]):
        _fail("ENDPOINT_NOT_VERIFIED", "Frozen credential, region or workspace context does not match.", 3)
    return pair


PROVIDER_STATUSES = {"PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELED", "UNKNOWN"}
USAGE_FIELDS = {"video_count", "duration", "input_video_duration", "output_video_duration", "fps", "SR", "ratio"}


def _query(client, submission, key, *, timeout=60, deadline=None):
    _trusted_submission(submission)
    if _now() >= _date(submission["created_at"]) + dt.timedelta(hours=24):
        _unavailable(None, "Provider task 24-hour lifetime elapsed.")
    wan = submission["wan"]
    base = wan["inference_base_url"].rstrip("/")
    provider = submission["provider_task_id"]
    if not _provider_id(provider):
        _fail("SUBMISSION_UNKNOWN", "Only a verified frozen provider task may be queried.", 5)
    url = base + "/tasks/" + provider
    _url(url, {urlsplit(base).hostname}, path=submission["network"]["base_path"] + "/tasks/" + provider)
    deadline = _monotonic() + timeout if deadline is None else deadline
    content = bytearray()
    with client.stream("GET", url, headers={"Authorization": "Bearer " + key,
                       "Accept-Encoding": "identity"}, timeout=_remaining(deadline, timeout)) as response:
        _remaining(deadline)
        if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
            _fail("QUERY_FAILED", "Provider query was unsuccessful or compressed.", 4)
        declared = response.headers.get("content-length")
        if declared is not None and not 0 < int(declared) <= 1024 * 1024:
            _fail("QUERY_FAILED", "Provider response was oversized or empty.", 4)
        chunks = iter(response.iter_bytes())
        while True:
            response.request.extensions.setdefault("timeout", {})["read"] = _remaining(deadline, timeout)
            try:
                chunk = next(chunks)
            except StopIteration:
                break
            _remaining(deadline)
            if len(content) + len(chunk) > 1024 * 1024:
                _fail("QUERY_FAILED", "Provider response was oversized.", 4)
            content.extend(chunk)
    body = json.loads(content)
    if not isinstance(body, dict):
        _fail("QUERY_FAILED", "Provider response is not a JSON object.", 4)
    if _contains_key(body, key):
        _fail("QUERY_FAILED", "Credential reflection in the provider response was rejected.", 4)
    output = body.get("output", {})
    if output.get("task_id") != provider or output.get("task_status") not in PROVIDER_STATUSES:
        _fail("QUERY_FAILED", "Query response does not match the frozen task.", 4)
    return body


def _result(task, submission, body):
    from video_object_edit.storage.state import locked
    output = body["output"]
    # Keep recognized usage values as returned; never dump untrusted response text.
    usage = {key: value for key, value in body.get("usage", {}).items() if key in USAGE_FIELDS}
    _nonsecret(usage)
    with locked(task):
        data = _read(task, "result.json", {"download_batches": {}})
        data.update(provider_task_id=submission["provider_task_id"], provider_status=output["task_status"],
                    usage=usage or None, actual_bill="UNKNOWN", observed_at=_stamp(_now()))
        _write(task, "result.json", data)
    return data


def _unavailable(batch_id, message="Artifact unavailable in this batch; only an explicit new wait may create another batch."):
    _fail("ARTIFACT_UNAVAILABLE", message, 4, {"batch_id": batch_id})


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, TypeError):
        return False
    except PermissionError:
        return True


def _start_batch(task, request_ref, batch_id):
    from video_object_edit.storage.state import locked
    if request_ref is not None:
        if not isinstance(request_ref, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_ref):
            _fail("CONFIG_INVALID", "An explicit wait request reference must be a nonsecret identifier.")
    with locked(task):
        data = _read(task, "result.json", {"download_batches": {}})
        batches = data.setdefault("download_batches", {})
        if batch_id is not None:
            batch = batches.get(batch_id)
            if batch is None or (request_ref is not None and batch["request_ref"] != request_ref):
                _fail("BATCH_INVALID", "Recovery batch/request reference does not exist or match.")
        else:
            batch = next((b for b in batches.values() if request_ref is not None and b["request_ref"] == request_ref), None)
            if batch is None:
                batch_id = uuid.uuid4().hex
                batch = {"batch_id": batch_id, "request_ref": request_ref or uuid.uuid4().hex,
                         "attempts": 0, "refreshes": 0, "created_at": _stamp(_now()),
                         "url_obtained": False, "completed": False, "terminal": False}
                batches[batch_id] = batch
        if batch.get("owner") and _alive(batch.get("owner_pid")):
            _fail("TASK_BUSY", "This download batch is already being observed.", 6)
        local_raw = _path(task, "generated/raw.mp4").exists()
        if (batch.get("terminal") or batch["attempts"] >= 3) and not local_raw:
            _unavailable(batch["batch_id"])
        batch["owner"], batch["owner_pid"] = uuid.uuid4().hex, os.getpid()
        _write(task, "result.json", data)
        return copy.deepcopy(batch)


def _batch_change(task, batch, *, attempt=False, refresh=False, **updates):
    from video_object_edit.storage.state import locked
    with locked(task):
        data = _read(task, "result.json")
        saved = data["download_batches"][batch["batch_id"]]
        if saved.get("owner") != batch.get("owner"):
            _fail("TASK_BUSY", "Download batch ownership changed.", 6)
        if attempt:
            if saved["attempts"] >= 3:
                _unavailable(batch["batch_id"])
            saved["attempts"] += 1
        if refresh:
            if saved["refreshes"] >= 1:
                _unavailable(batch["batch_id"], "This batch already consumed its one URL refresh.")
            saved["refreshes"] += 1
        saved.update(updates)
        _write(task, "result.json", data)
        batch.update(saved)


def _validate_download(path):
    from video_object_edit.media.media import probe
    return probe(str(path), kind="video", mode="offline")


def _publish_download(task, temporary, batch):
    from video_object_edit.storage.state import locked, register_asset
    metadata = _validate_download(temporary)  # Complete decode/probe before publication.
    with Path(temporary).open("rb") as stream:
        published_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    _batch_change(task, batch, published_sha256=published_hash)
    target = _path(task, "generated/raw.mp4")
    with locked(task):
        if target.exists():
            _fail("ARTIFACT_EXISTS", "Immutable raw already exists; it is not overwritten.", 4)
        os.link(temporary, target)  # Atomic no-clobber publication of the completed file.
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        record = register_asset(task, str(target), kind="video", metadata={**metadata, "asset_id": "raw"})
    _batch_change(task, batch, completed=True)
    _phase(task, "DOWNLOADED", "SUCCEEDED")
    return record


def _existing_raw(task, batch):
    from video_object_edit.storage.state import locked, register_asset
    target = _path(task, "generated/raw.mp4")
    if not target.exists():
        return None
    manifest = _read(task, "manifest.json")
    asset = manifest.get("assets", {}).get("raw")
    with target.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if asset:
        _asset_hash(task, asset)
        if digest != asset["sha256"]:
            _fail("ASSET_CHANGED", "Published raw bytes changed.", 3)
    else:
        # A crash between no-clobber publish and manifest fsync must not redownload.
        if digest != batch.get("published_sha256"):
            _fail("ASSET_CHANGED", "Unregistered raw has no matching durable publication fingerprint.", 3)
        metadata = _validate_download(target)
        with locked(task):
            asset = register_asset(task, str(target), kind="video", metadata={**metadata, "asset_id": "raw"})
    _batch_change(task, batch, completed=True)
    _phase(task, "DOWNLOADED", "SUCCEEDED")
    return asset


class _ObservationTimeout(Exception):
    """End only this observation window, not the provider task or batch."""


def _remaining(deadline, maximum=60):
    remaining = deadline - _monotonic()
    if remaining <= 0:
        raise _ObservationTimeout from None
    return min(maximum, remaining)


def _artifact_invalid(task, batch, message):
    # The provider served a definitive but invalid artifact: stop the batch, never refetch it.
    _batch_change(task, batch, terminal=True)
    _unavailable(batch["batch_id"], message)


def _download(client, task, submission, key, url, batch, deadline):
    import httpx
    parent = _path(task, "generated")
    parent.mkdir(mode=0o700, exist_ok=True)
    while batch["attempts"] < 3:
        _remaining(deadline)
        try:
            trusted = _trusted_submission(submission)
            _url(url, set(submission["network"]["download_hosts"]) & set(trusted["download_hosts"]), query=True)
        except Exception:
            _batch_change(task, batch, terminal=True)
            _unavailable(batch["batch_id"], "Result URL/redirect host is not independently verified.")
        _batch_change(task, batch, attempt=True)  # Persist before every HTTP hop, including redirects.
        temporary = None
        try:
            client.cookies.clear()
            with client.stream("GET", url, timeout=_remaining(deadline, 180)) as response:
                _remaining(deadline)
                if response.status_code in {301, 302, 303, 307, 308}:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                if response.status_code in {401, 403, 404, 410}:
                    if batch["refreshes"] < 1:
                        _batch_change(task, batch, refresh=True)
                        body = _query(client, submission, key, timeout=_remaining(deadline), deadline=deadline)
                        _remaining(deadline)
                        _result(task, submission, body)
                        url = body["output"].get("video_url", "")
                    continue
                if response.status_code != 200:
                    continue
                if (response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "video/mp4"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                    continue
                declared = response.headers.get("content-length")
                if declared is not None:
                    # Bound conversion to significant ASCII digits; leading zeros are legal.
                    digits = declared.lstrip("0")
                    declared = (int(digits) if len(digits) <= len(str(DOWNLOAD_MAX_BYTES))
                                and re.fullmatch(r"[0-9]+", digits) else 0)
                    if not 0 < declared <= DOWNLOAD_MAX_BYTES:
                        _artifact_invalid(task, batch, "Invalid download Content-Length.")
                fd, name = tempfile.mkstemp(prefix=".wan-", suffix=".mp4", dir=parent)
                temporary = Path(name)
                size = 0
                with os.fdopen(fd, "wb") as stream:
                    chunks = iter(response.iter_bytes())
                    while True:
                        # httpcore reads the public request timeout extension on each
                        # receive. Tighten it before every streamed network chunk.
                        remaining = _remaining(deadline, 180)
                        response.request.extensions.setdefault("timeout", {})["read"] = remaining
                        try:
                            chunk = next(chunks)
                        except StopIteration:
                            break
                        _remaining(deadline)
                        size += len(chunk)
                        if size > DOWNLOAD_MAX_BYTES:
                            _artifact_invalid(task, batch, "Downloaded media exceeds the plugin size limit.")
                        stream.write(chunk)
                    if size == 0 or (declared is not None and size != declared):
                        _artifact_invalid(task, batch, "Incomplete downloaded media.")
                    stream.flush()
                    os.fsync(stream.fileno())
                _remaining(deadline)
                return _publish_download(task, temporary, batch)
        except _ObservationTimeout:
            raise
        except Exception as error:
            # No raw exception text/URL/authentication field enters persistent data.
            if _path(task, "generated/raw.mp4").exists():
                _unavailable(batch["batch_id"], "Raw was published but indexing failed; resume this batch locally without another download.")
            # Only transport failures spend another attempt; VideoEditErrors (invalid artifact,
            # failed refresh query) and local faults stop the batch with their own code.
            if not isinstance(error, httpx.TransportError):
                raise
            if batch["attempts"] >= 3:
                break
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    _remaining(deadline)
    _unavailable(batch["batch_id"])


def wait(task, *, request_ref=None, batch_id=None, timeout_s=1800):
    """Explicit calls create batches; automatic recovery must supply its batch_id."""
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or not 0 < timeout_s <= 1800:
        _fail("CONFIG_INVALID", "Observation timeout must be positive and at most 30 minutes.")
    submission = _read(task, "submission.json")
    if not _provider_id(submission.get("provider_task_id")):
        _fail("SUBMISSION_UNKNOWN", "No frozen provider task ID. Reconcile without resubmitting.", 5)
    _trusted_submission(submission)
    key = _key(submission["credential_ref"])
    if _now() >= _date(submission["created_at"]) + dt.timedelta(hours=24):
        _unavailable(batch_id, "Provider task/result 24-hour lifetime elapsed; no new generation is started.")
    batch = _start_batch(task, request_ref, batch_id)
    try:
        asset = _existing_raw(task, batch)
        if asset is not None:
            return {"phase": "DOWNLOADED", "provider_task_id": submission["provider_task_id"],
                    "batch_id": batch["batch_id"], "asset": asset}
        deadline, delay = _monotonic() + timeout_s, 15
        # No signed URL is persisted: reobtaining one after interruption uses this batch's sole refresh.
        if batch["url_obtained"]:
            _batch_change(task, batch, refresh=True)
        with _client() as client:
            status = "PENDING"
            while _monotonic() < deadline:
                body = _query(client, submission, key, timeout=_remaining(deadline), deadline=deadline)
                _result(task, submission, body)
                status = body["output"]["task_status"]
                _remaining(deadline)
                if status == "SUCCEEDED":
                    _batch_change(task, batch, url_obtained=True)
                    asset = _download(client, task, submission, key, body["output"].get("video_url", ""), batch, deadline)
                    return {"phase": "DOWNLOADED", "provider_task_id": submission["provider_task_id"],
                            "batch_id": batch["batch_id"], "asset": asset, "actual_bill": "UNKNOWN"}
                if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                    return {"phase": "PROVIDER_TERMINAL", "provider_status": status,
                            "provider_task_id": submission["provider_task_id"], "batch_id": batch["batch_id"]}
                remaining = deadline - _monotonic()
                if remaining > 0:
                    _sleep(min(delay, remaining))
                    delay = min(60, delay * 2)
            return {"phase": "WAITING", "provider_status": status, "provider_task_id": submission["provider_task_id"],
                    "batch_id": batch["batch_id"], "next_action": "Continue the same task/batch; observation timeout is not task failure."}
    except _ObservationTimeout:
        return {"phase": "WAITING", "provider_status": status, "provider_task_id": submission["provider_task_id"],
                "batch_id": batch["batch_id"], "actual_bill": "UNKNOWN",
                "next_action": "Observation deadline elapsed; resume the same batch without resetting its attempt/refresh limits."}
    except Exception as error:
        from video_object_edit.contracts import VideoEditError
        if isinstance(error, VideoEditError):
            details = dict(error.details) if isinstance(error.details, dict) else {}
            details["batch_id"] = batch["batch_id"]
            _fail(error.code, error.message, error.exit_code, details)
        _fail("QUERY_FAILED", "Provider observation or artifact persistence failed; do not submit again.", 4,
              {"batch_id": batch["batch_id"]})
    finally:
        _batch_change(task, batch, owner=None, owner_pid=None)


def reconcile(task, provider_task_id, evidence):
    """A supplied ID is a candidate, never proof of another paid task's identity."""
    from video_object_edit.storage.state import locked
    if not _provider_id(provider_task_id) or not isinstance(evidence, dict):
        _fail("CONFIG_INVALID", "Candidate provider ID and nonsecret evidence are required.")
    _nonsecret(evidence)
    with locked(task):
        original = _read(task, "submission.json")
        if original.get("provider_task_id"):
            if original["provider_task_id"] != provider_task_id:
                _fail("RECONCILE_MISMATCH", "A known task cannot be rebound to another provider task.", 5)
            return {"phase": "SUBMITTED", "provider_task_id": provider_task_id}
        request = _read(task, "request.json")
    candidate = {**original, "provider_task_id": provider_task_id}
    key = _key(original["credential_ref"])
    if _now() >= _date(original["created_at"]) + dt.timedelta(hours=24):
        return {"phase": "SUBMISSION_UNKNOWN", "provider_task_id": None, "missing_evidence": ["provider_task_expired"]}
    try:
        with _client() as client:
            body = _query(client, candidate, key)
    except Exception:
        return {"phase": "SUBMISSION_UNKNOWN", "provider_task_id": None, "missing_evidence": ["authenticated_provider_record"]}
    output = body["output"]
    missing = []
    if output.get("model", body.get("model")) != original["wan"]["model"]:
        missing.append("provider_model")
    if output.get("orig_prompt") != request["input"]["prompt"]:
        missing.append("provider_original_prompt")
    account = original["credential_ref"].get("account_id")
    if not account or output.get("account_id", body.get("account_id")) != account:
        missing.append("provider_account_context")
    try:
        if abs((_date(output.get("submit_time")) - _date(original["created_at"])).total_seconds()) > 120:
            missing.append("provider_submit_time")
    except Exception:
        missing.append("provider_submit_time")
    if not evidence.get("consent_ref"):
        missing.append("user_binding_consent")
    if missing:
        return {"phase": "SUBMISSION_UNKNOWN", "provider_task_id": None, "missing_evidence": missing}
    with locked(task):
        current = _read(task, "submission.json")
        if current != original:
            _fail("RECONCILE_MISMATCH", "Submission changed during reconciliation.", 5)
        current.update(status="SUBMITTED", provider_task_id=provider_task_id,
                       reconciliation={"consent_ref": evidence["consent_ref"], "checked_at": _stamp(_now()),
                                       "verified": ["model", "original_prompt", "account_context", "submit_time"]})
        _write(task, "submission.json", current)
    return {"phase": "SUBMITTED", "provider_task_id": provider_task_id}
