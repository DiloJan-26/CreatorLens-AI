from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest
from importlib.metadata import version
import math
from pathlib import Path
from threading import Lock

from fastembed import TextEmbedding
from fastembed.common.preprocessor_utils import load_tokenizer
from tokenizers import Tokenizer

from app.core.config import get_settings
from app.core.failures import Failure
from app.services.hash_service import hash_payload


# Limit padding to a small group when a batch contains near-limit passages.
EMBEDDING_BATCH_SIZE = 8
EMBEDDING_PREPROCESSING = "strip-plain-embed-special-tokens-v1"


class EmbeddingInputError(ValueError):
    """The supplied text cannot be embedded without changing its content."""


class EmbeddingOutputError(RuntimeError):
    """FastEmbed returned unusable vectors or a mismatched batch."""

    failure = Failure("EMBEDDING_OUTPUT_INVALID", "embedding", "output_validation",
                      "Embedding inference returned invalid vectors.")


@contextmanager
def _embedding_stage(code, stage, message):
    try:
        yield
    except Exception as exc:
        exc.failure = Failure(code, "embedding", stage, message)
        raise


@dataclass(frozen=True)
class EmbeddingTokenBudget:
    _tokenizer: Tokenizer
    max_tokens: int

    def count(self, text: str) -> int:
        # The active document and query paths both call plain embed() on stripped text.
        return len(self._tokenizer.encode(text.strip(), add_special_tokens=True).ids)

    def fits(self, text: str) -> bool:
        return self.count(text) <= self.max_tokens


@dataclass
class _EmbeddingRuntime:
    name: str
    model: TextEmbedding
    budget: EmbeddingTokenBudget
    dimension: int
    artifact_digest: str | None = None
    inference_ready: bool = False
    verified_dimension: int | None = None


_runtime: _EmbeddingRuntime | None = None
_runtime_lock = Lock()


def _get_runtime() -> _EmbeddingRuntime:
    global _runtime

    name = get_settings().embedding_model_name
    with _runtime_lock:
        if _runtime is None or _runtime.name != name:
            # Resolves exactly the FastEmbed snapshot used by inference. Lazy loading
            # lets chunk-only callers tokenize without allocating an ONNX session.
            with _embedding_stage("EMBEDDING_INITIALIZATION_FAILED", "model_assets",
                                  "Embedding model assets could not be initialized."):
                model = TextEmbedding(model_name=name, lazy_load=True)
                backend = model.model
            with _embedding_stage("EMBEDDING_INITIALIZATION_FAILED", "tokenizer",
                                  "The embedding tokenizer could not be initialized."):
                tokenizer, _ = load_tokenizer(Path(backend._model_dir))
                max_tokens = tokenizer.truncation["max_length"]
                tokenizer.no_truncation()
                tokenizer.no_padding()
            # The counting tokenizer is private to this runtime and never changed
            # after publication. FastEmbed owns its separate inference tokenizer.
            _runtime = _EmbeddingRuntime(
                name, model, EmbeddingTokenBudget(tokenizer, max_tokens),
                backend.model_description.dim,
            )
        return _runtime


def _inference_model(runtime: _EmbeddingRuntime) -> TextEmbedding:
    with _runtime_lock:
        if not runtime.inference_ready:
            with _embedding_stage("EMBEDDING_INITIALIZATION_FAILED", "onnx",
                                  "The embedding inference runtime could not be initialized."):
                runtime.model.model.load_onnx_model()
            runtime.inference_ready = True
        return runtime.model


def get_embedding_model() -> TextEmbedding:
    return _inference_model(_get_runtime())


def get_embedding_token_budget() -> EmbeddingTokenBudget:
    return _get_runtime().budget


@dataclass(frozen=True)
class EmbeddingSpace:
    model: str
    dimension: int
    version: str


def get_embedding_space() -> EmbeddingSpace:
    """Fingerprint the loaded assets once per process without starting ONNX."""
    runtime = _get_runtime()
    with _runtime_lock:
        if runtime.artifact_digest is None:
            backend = runtime.model.model
            model_dir = Path(backend._model_dir)
            description = backend.model_description
            assets = {
                "config.json", "tokenizer.json", "tokenizer_config.json",
                "special_tokens_map.json", description.model_file,
                *(description.additional_files or ()),
            }
            digests = {}
            for asset in sorted(assets):
                path = model_dir / asset
                if asset == "special_tokens_map.json" and not path.is_file():
                    continue
                with path.open("rb") as stream:
                    digests[asset] = file_digest(stream, "sha256").hexdigest()
            runtime.artifact_digest = hash_payload({
                "assets": digests,
                "fastembed": version("fastembed"),
                "tokenizers": version("tokenizers"),
            })
    digest = hash_payload({
        "model": runtime.name,
        "assets": runtime.artifact_digest,
        "operator_version": get_settings().embedding_model_version,
        "dimension": runtime.dimension,
        "distance": "Cosine",
        "max_tokens": runtime.budget.max_tokens,
        "preprocessing": EMBEDDING_PREPROCESSING,
    })
    return EmbeddingSpace(runtime.name, runtime.dimension, digest)


def validate_embedding_inputs(texts: list[str]) -> None:
    """Check text before reusing an existing embedding or vector cache entry."""
    _prepare_inputs(texts, get_embedding_token_budget())


def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        raise EmbeddingInputError("At least one text value is required for embedding.")

    runtime = _get_runtime()
    prepared = _prepare_inputs(texts, runtime.budget)
    model = _inference_model(runtime)
    embeddings = _inference_vectors(model, prepared)
    vectors: list[list[float]] = []
    for embedding in embeddings:
        if len(vectors) == len(prepared):
            raise EmbeddingOutputError("Embedding output count does not match input count.")
        try:
            vector = [float(value) for value in embedding]
        except (TypeError, ValueError, OverflowError) as exc:
            raise EmbeddingOutputError("Embedding output is not a numeric vector.") from exc
        if len(vector) != runtime.dimension or not all(math.isfinite(value) for value in vector):
            raise EmbeddingOutputError("Embedding output has an invalid dimension or value.")
        vectors.append(vector)
    if len(vectors) != len(prepared):
        raise EmbeddingOutputError("Embedding output count does not match input count.")
    return vectors


def _inference_vectors(model, prepared):
    with _embedding_stage("EMBEDDING_INFERENCE_FAILED", "inference", "Embedding inference failed."):
        yield from model.embed(prepared, batch_size=EMBEDDING_BATCH_SIZE)


def embed_query(text: str) -> list[float]:
    return embed_texts([text])[0]


def get_embedding_dimension() -> int:
    runtime = _get_runtime()
    if runtime.verified_dimension is None:
        runtime.verified_dimension = len(embed_query("CreatorLens embedding health check."))
    return runtime.verified_dimension


def _prepare_inputs(texts: list[str], budget: EmbeddingTokenBudget) -> list[str]:
    if not texts:
        raise EmbeddingInputError("At least one text value is required for embedding.")

    prepared = []
    for index, text in enumerate(texts, start=1):
        if not isinstance(text, str) or not (value := text.strip()):
            raise EmbeddingInputError(f"Embedding input {index} must contain text.")
        count = budget.count(value)
        if count > budget.max_tokens:
            raise EmbeddingInputError(
                f"Embedding input {index} has {count} tokens. The limit is {budget.max_tokens}."
            )
        prepared.append(value)
    return prepared
