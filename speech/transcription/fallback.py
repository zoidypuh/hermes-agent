"""Opt-in local STT recovery, with provider-specific upload preparation per attempt."""

from contextlib import ExitStack
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from typing import Any, Optional

from speech.transcription.settings import CLOUD_STT_PROVIDERS

logger = logging.getLogger("speech.transcription.transcriber")
LOCAL_STT_PROVIDERS = frozenset({"local", "local_command"})


def local_stt_fallback_provider(stt_config: dict, provider: str) -> Optional[str]:
    """A selected local backend may recover with xAI only when explicitly opted in."""
    selected = stt_config.get("provider")
    is_local = provider in LOCAL_STT_PROVIDERS or (provider == "none" and selected in LOCAL_STT_PROVIDERS)
    return "xai" if is_local and stt_config.get("fallback_provider") == "xai" else None


def available_stt_provider(stt_config: dict, provider: str) -> str:
    """Let voice capture start when the selected local backend is missing but recovery is usable."""
    from speech.transcription import transcriber as tt

    if (provider == "none" and tt.is_stt_enabled(stt_config)
            and local_stt_fallback_provider(stt_config, provider)):
        try:
            if tt._has_xai_stt_credentials():
                return "xai"
        except Exception:
            logger.debug("Cannot check xAI transcription availability", exc_info=True)
    return provider


def _transcribe_provider_attempt(
    file_path: str, provider: str, stt_config: dict[str, Any],
    model: Optional[str], source: Optional[str],
) -> dict[str, Any]:
    # Late binding preserves the facade's provider/codec patch seams without an import cycle.
    from speech.transcription import transcriber as tt

    # A missing local backend has no attempt-owned conversion; the fallback prepares the original.
    if provider == "none" and local_stt_fallback_provider(stt_config, provider):
        return tt._no_provider_error(provider, stt_config)
    is_local = provider in LOCAL_STT_PROVIDERS
    with ExitStack() as cleanup:
        if not is_local and Path(file_path).suffix.lower() == ".caf":
            work_dir = cleanup.enter_context(TemporaryDirectory(prefix="hermes-caf-", ignore_cleanup_errors=True))
            file_path = tt._convert_caf_to_wav(file_path, work_dir)
            if not file_path:
                return tt._error_result("CAF audio could not be converted to WAV.")
        if provider in CLOUD_STT_PROVIDERS:
            trimmed = tt._trim_silence_for_cloud_stt(file_path, stt_config)
            if trimmed:
                file_path = trimmed
                cleanup.callback(shutil.rmtree, str(Path(trimmed).parent), ignore_errors=True)
        if not is_local:
            limit = tt.upload_limit(provider, tt._limit_model_name(provider, stt_config, model))
            if tt.exceeds_upload_limit(file_path, limit):
                hints = tt._resolve_dispatch_hints(file_path, provider, stt_config, model, source)
                return tt.transcribe_oversized(
                    file_path, limit, lambda part: tt._route_stt_provider(part, provider, stt_config, *hints))
        return tt._dispatch_stt_provider(file_path, provider, stt_config, model, source)


def transcribe_with_local_fallback(
    file_path: str, provider: str, stt_config: dict[str, Any],
    model: Optional[str] = None, source: Optional[str] = None,
) -> dict[str, Any]:
    result = _transcribe_provider_attempt(file_path, provider, stt_config, model, source)
    fallback = local_stt_fallback_provider(stt_config, provider)
    if result.get("success") or result.get("no_speech") or not fallback:
        return result

    local_provider = provider if provider in LOCAL_STT_PROVIDERS else stt_config["provider"]
    logger.info("STT provider %s failed; retrying this recording with %s", local_provider, fallback)
    # A local model override must not be carried into the cloud provider's hook/model selection.
    # Keep the recovery upload guard; explicitly selected cloud providers use
    # their own upload limits and split long recordings into smaller requests.
    from speech.transcription import transcriber as tt
    recovered = (tt._validate_audio_file(file_path, enforce_size_limit=True)
                 or _transcribe_provider_attempt(file_path, fallback, stt_config, None, source))
    recovered = {**recovered, "fallback_from": local_provider}
    if not recovered.get("success") and not recovered.get("no_speech"):
        recovered["error"] = (
            f"{local_provider} STT failed: {result.get('error', 'unknown error')}; "
            f"xAI STT fallback failed: {recovered.get('error', 'unknown error')}"
        )
    return recovered
