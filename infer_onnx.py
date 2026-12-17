#!/usr/bin/env python3
"""
Gipformer ONNX Inference - Vietnamese ASR
Uses sherpa-onnx for fast, cross-platform speech recognition.

Usage:
    python infer_onnx.py --audio data/audio1.wav
    python infer_onnx.py --audio data/audio1.wav --quantize int8
    python infer_onnx.py --audio data/audio1.wav --version 1
    python infer_onnx.py --audio data/audio1.wav --model-dir ./huggingface/gipformer1.5-68M-rnnt
    python infer_onnx.py --audio file1.wav file2.wav --num-threads 4
    python infer_onnx.py --audio data/audio1.wav --streaming --show-partials
"""

import argparse
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

try:
    import sherpa_onnx
except ImportError as e:
    print(f"Error: could not import sherpa-onnx ({e}).")
    print("Install it with: pip install sherpa-onnx sherpa-onnx-core")
    print(
        "Note: as of sherpa-onnx 1.13, the native libs (libonnxruntime.so) live "
        "in the separate 'sherpa-onnx-core' package — both must be installed."
    )
    sys.exit(1)

try:
    from huggingface_hub import hf_hub_download
except ImportError:
    print("Error: huggingface_hub is not installed.")
    print("Install it with: pip install huggingface_hub")
    sys.exit(1)

# HuggingFace repo per model version. All repos use the same canonical
# filenames (encoder.onnx, decoder.onnx, joiner.onnx, tokens.txt, ...).
REPO_IDS = {
    "1": "g-group-ai-lab/gipformer-68M-rnnt",
    "1.5": "g-group-ai-lab/gipformer1.5-68M-rnnt",
}
# Streaming (causal) models, decoded in 640 ms chunks as the audio arrives.
STREAMING_REPO_IDS = {
    "1.5": "g-group-ai-lab/gipformer1.5-68M-rnnt-streaming",
}
DEFAULT_VERSION = "1.5"

SAMPLE_RATE = 16000
FEATURE_DIM = 80

# Streaming: audio is fed in pieces of this length, like a live source.
STREAM_PIECE_SEC = 0.1
# Silence appended at the end of the audio. The encoder needs audio after the
# last word to finish its final chunk; with less, the last words are dropped.
TAIL_PADDING_SEC = 1.0

ONNX_FILES = {
    "fp32": {
        "encoder": "encoder.onnx",
        "decoder": "decoder.onnx",
        "joiner": "joiner.onnx",
    },
    "int8": {
        "encoder": "encoder.int8.onnx",
        "decoder": "decoder.int8.onnx",
        "joiner": "joiner.int8.onnx",
    },
}

TOKENS_FILE = "tokens.txt"


def load_model(
    quantize: str = "int8",
    version: str = DEFAULT_VERSION,
    model_dir: str = None,
    streaming: bool = False,
) -> dict:
    """Resolve the ONNX model files, downloading them from HuggingFace if needed.

    Args:
        quantize: "fp32" for full precision, "int8" for quantized (smaller, faster).
        version: Model version key, see REPO_IDS and STREAMING_REPO_IDS.
        model_dir: Local directory holding the model files. When given, nothing
            is downloaded and the files are read straight from disk.
        streaming: Fetch the streaming model of `version` instead of the offline one.

    Returns:
        Dict with local paths to encoder, decoder, joiner, and tokens files.
    """
    filenames = dict(ONNX_FILES[quantize], tokens=TOKENS_FILE)

    if model_dir:
        directory = Path(model_dir).expanduser()
        if not directory.is_dir():
            print(f"Error: model directory not found: {directory}")
            sys.exit(1)

        print(f"Loading {quantize} model from {directory}...")
        paths = {}
        for key, filename in filenames.items():
            path = directory / filename
            if not path.exists():
                print(f"Error: missing '{filename}' in {directory}")
                sys.exit(1)
            paths[key] = str(path)
        return paths

    repo_id = (STREAMING_REPO_IDS if streaming else REPO_IDS)[version]
    print(f"Downloading {quantize} model from {repo_id}...")

    try:
        paths = {
            key: hf_hub_download(repo_id=repo_id, filename=filename)
            for key, filename in filenames.items()
        }
    except Exception as e:
        print(f"Error: could not fetch the model from {repo_id} ({e}).")
        print("Pass --model-dir to load the model from a local directory instead.")
        sys.exit(1)

    print("Model downloaded successfully.")
    return paths


def read_audio(filename: str) -> tuple:
    """Read an audio file and return float32 samples and sample rate.

    Supports WAV, FLAC, OGG, and other formats via soundfile.
    """
    samples, sample_rate = sf.read(filename, dtype="float32")

    # Convert stereo to mono if needed
    if samples.ndim > 1:
        samples = samples.mean(axis=1)

    return samples, sample_rate


def create_recognizer(
    model_paths: dict,
    num_threads: int = 4,
    decoding_method: str = "greedy_search",
) -> sherpa_onnx.OfflineRecognizer:
    """Create a sherpa-onnx OfflineRecognizer for transducer decoding."""
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=model_paths["encoder"],
        decoder=model_paths["decoder"],
        joiner=model_paths["joiner"],
        tokens=model_paths["tokens"],
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=FEATURE_DIM,
        decoding_method=decoding_method,
    )


def create_streaming_recognizer(
    model_paths: dict,
    num_threads: int = 4,
    decoding_method: str = "greedy_search",
) -> sherpa_onnx.OnlineRecognizer:
    """Create a sherpa-onnx OnlineRecognizer for streaming transducer decoding.

    Endpoint detection is on: a pause in speech closes the current sentence.
    """
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        encoder=model_paths["encoder"],
        decoder=model_paths["decoder"],
        joiner=model_paths["joiner"],
        tokens=model_paths["tokens"],
        num_threads=num_threads,
        sample_rate=SAMPLE_RATE,
        feature_dim=FEATURE_DIM,
        decoding_method=decoding_method,
        enable_endpoint_detection=True,
    )


def transcribe(recognizer: sherpa_onnx.OfflineRecognizer, audio_path: str) -> str:
    """Transcribe a single audio file.

    Returns the recognized text.
    """
    samples, sample_rate = read_audio(audio_path)

    stream = recognizer.create_stream()
    stream.accept_waveform(sample_rate, samples)
    recognizer.decode_streams([stream])

    return stream.result.text.strip()


def transcribe_streaming(
    recognizer: sherpa_onnx.OnlineRecognizer,
    audio_path: str,
    show_partials: bool = False,
) -> str:
    """Transcribe a single audio file with the streaming model.

    The audio is fed in STREAM_PIECE_SEC pieces, as a microphone or a phone
    line would deliver it, and decoded as soon as a chunk is complete. Each
    pause in speech (endpoint) closes a sentence. Returns the full text.
    """
    samples, sample_rate = read_audio(audio_path)
    stream = recognizer.create_stream()
    sentences = []
    shown = ""

    def decode() -> None:
        nonlocal shown
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)
        text = " ".join(sentences + [recognizer.get_result(stream).strip()]).strip()
        if show_partials and text != shown:
            print(f"  ...   {text}")
            shown = text

    step = int(sample_rate * STREAM_PIECE_SEC)
    for start in range(0, len(samples), step):
        stream.accept_waveform(sample_rate, samples[start : start + step])
        decode()
        if recognizer.is_endpoint(stream):
            sentence = recognizer.get_result(stream).strip()
            if sentence:
                sentences.append(sentence)
            recognizer.reset(stream)

    # End of audio: flush the last chunk with trailing silence.
    tail = np.zeros(int(sample_rate * TAIL_PADDING_SEC), dtype=np.float32)
    stream.accept_waveform(sample_rate, tail)
    stream.input_finished()
    decode()
    sentence = recognizer.get_result(stream).strip()
    if sentence:
        sentences.append(sentence)

    return " ".join(sentences)


def main():
    parser = argparse.ArgumentParser(
        description="Gipformer ONNX Inference - Vietnamese ASR",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
        "  python infer_onnx.py --audio data/audio1.wav\n"
        "  python infer_onnx.py --audio data/audio1.wav --quantize fp32\n"
        "  python infer_onnx.py --audio data/audio1.wav --version 1\n"
        "  python infer_onnx.py --audio data/audio1.wav --model-dir ./local/model\n"
        "  python infer_onnx.py --audio f1.wav f2.wav --num-threads 4\n"
        "  python infer_onnx.py --audio data/audio1.wav --streaming --show-partials\n",
    )
    parser.add_argument(
        "--audio",
        type=str,
        nargs="+",
        required=True,
        help="Path(s) to audio file(s) to transcribe",
    )
    parser.add_argument(
        "--version",
        type=str,
        choices=sorted(REPO_IDS),
        default=DEFAULT_VERSION,
        help=f"Gipformer model version (default: {DEFAULT_VERSION})",
    )
    parser.add_argument(
        "--model-dir",
        type=str,
        default=None,
        help="Load the model from a local directory instead of HuggingFace",
    )
    parser.add_argument(
        "--quantize",
        type=str,
        choices=["fp32", "int8"],
        default="fp32",
        help="Model precision: fp32 (full, default) or int8 (quantized)",
    )
    parser.add_argument(
        "--num-threads",
        type=int,
        default=4,
        help="Number of threads for inference (default: 4)",
    )
    parser.add_argument(
        "--decoding-method",
        type=str,
        choices=["greedy_search", "modified_beam_search"],
        default="modified_beam_search",
        help="Decoding method (default: modified_beam_search)",
    )
    parser.add_argument(
        "--streaming",
        action="store_true",
        help="Use the streaming model: the audio is decoded in 640 ms chunks "
        "as it arrives, as in live transcription",
    )
    parser.add_argument(
        "--show-partials",
        action="store_true",
        help="With --streaming, print the partial text after every chunk",
    )
    args = parser.parse_args()

    if args.show_partials and not args.streaming:
        parser.error("--show-partials requires --streaming")
    if args.streaming and not args.model_dir and args.version not in STREAMING_REPO_IDS:
        parser.error(
            f"there is no streaming model for version {args.version} "
            f"(available: {', '.join(sorted(STREAMING_REPO_IDS))})"
        )

    # Resolve model files
    model_paths = load_model(
        args.quantize, args.version, args.model_dir, streaming=args.streaming
    )

    # Create recognizer
    make_recognizer = (
        create_streaming_recognizer if args.streaming else create_recognizer
    )
    recognizer = make_recognizer(
        model_paths,
        num_threads=args.num_threads,
        decoding_method=args.decoding_method,
    )

    # Transcribe each audio file
    for audio_path in args.audio:
        print(f"\n  File: {audio_path}")
        start = time.time()
        if args.streaming:
            text = transcribe_streaming(recognizer, audio_path, args.show_partials)
        else:
            text = transcribe(recognizer, audio_path)
        elapsed = time.time() - start

        audio_info = sf.info(audio_path)
        duration = audio_info.duration
        rtf = elapsed / duration if duration > 0 else 0

        print(f"  Text: {text}")
        print(f"  Time: {elapsed:.2f}s | Audio: {duration:.2f}s | RTF: {rtf:.3f}")


if __name__ == "__main__":
    main()
