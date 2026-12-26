# Native DashScope and MiniMax multimodal protocols

These presets use the universal router's `online_api` path. Onboard the exact preset and bind the capability to it. Online execution requires explicit authorization and a positive per-call cost ceiling. A DashScope credential can be reused across its presets.

| Preset | Protocol and endpoint | Input and output |
| --- | --- | --- |
| `dashscope-qwen3-asr-flash` | `dashscope_asr`, compatible-mode `/chat/completions` | One local audio artifact as an `input_audio` data URI. The instruction can supply transcription context. Returns transcript text. |
| `dashscope-cosyvoice-v2` | `dashscope_cosyvoice`, WebSocket `/api-ws/v1/inference` | Instruction text with the default system voice `longxiaochun_v2`. Writes a WAV artifact. |
| `dashscope-qwen-image-2-0-pro`, `dashscope-qwen-image-2-1-turbo` | `dashscope_image`, synchronous `/api/v1/services/aigc/multimodal-generation/generation` | Prompt and optional local reference images. Reads `output.choices[].message.content[].image` and saves one PNG. |
| `minimax-speech-02-hd` | `minimax_tts`, `/v1/t2a_v2` | Instruction text and the preset's `voice_setting`. Decodes `data.audio` from hex into a WAV artifact. |

Install with `pip install ".[cosyvoice]"` for the lightweight WebSocket client. If the extra is missing, CosyVoice returns `dependency_missing`. The HTTP adapters use the standard library.

Existing saved profiles for the four replaced endpoints are upgraded on read after validating the original route revision. The upgrade preserves the profile ID, credential reference, capabilities, and limits. The store persists the upgraded representation on its next save.

DashScope image URLs are downloaded from reviewed HTTPS DashScope result buckets without the API key or redirects. Signed URLs and provider error bodies are omitted from execution receipts. Each attempt makes one synthesis, generation, or transcription request with no automatic retries or model fallback. A successful image generation can require a separate download.

Provider references

- [Qwen-ASR HTTP API](https://www.alibabacloud.com/help/en/model-studio/qwen-asr-api-reference)
- [CosyVoice WebSocket API](https://www.alibabacloud.com/help/en/model-studio/cosyvoice-websocket-api)
- [Qwen-Image 2.0 API](https://www.alibabacloud.com/help/en/model-studio/qwen-image-api)
- [Qwen-Image 2.1 API](https://help.aliyun.com/en/model-studio/qwen-image-generation-and-editing-api-reference)
- [MiniMax synchronous TTS API](https://platform.minimax.io/docs/api-reference/speech-t2a-http)
