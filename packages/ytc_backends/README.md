# ytc-backends

Concrete media processing, machine learning inference, and residential social publishing backends for the Local-First Hybrid Video Intelligence Platform.

## Included Backends
- **FFmpeg (`ytc_backends.ffmpeg.FFmpegBackend`)**: Hardware-accelerated rendering (NVENC, libx264, QSV, AMF), probe, micro-proxy generation (720x1280 24fps CRF 25 faststart <1.5MB), WebP poster generation.
- **Whisper (`ytc_backends.whisper.WhisperBackend`)**: Subprocess-isolated Faster-Whisper ASR ensuring 100% VRAM release upon completion.
- **Vision (`ytc_backends.vision.VisionBackend`)**: YuNet ONNX face detection and smooth 9:16 vertical reframing.
- **Captions (`ytc_backends.captions.CaptionsBackend`)**: Dynamic karaoke-style ASS subtitle generation with exact word timing and margin wrapping.
- **Layouts (`ytc_backends.layouts.LayoutsBackend`)**: Compositions for interview split-screen, talking-head, and reaction layouts.
- **Social Publishing (`ytc_backends.publishing.SocialPublishBackend`)**: YouTube resumable chunked upload with `outcome_unknown` zero-blind-retry reconciliation, Instagram/Facebook Reels upload, local SHA-256 hash re-verification, and quota ledger gating.
- **Bridge (`ytc_backends.bridge.BridgeBackend`)**: Legacy pipeline invocation bridge.
