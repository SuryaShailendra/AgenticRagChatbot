import os

# Every test runs fully offline and free: deterministic embeddings, in-process
# index, no Bedrock calls. Set before app.config is imported anywhere.
os.environ.setdefault("EMBEDDING_BACKEND", "hash")
os.environ.setdefault("VECTOR_BACKEND", "local")
os.environ.setdefault("LOCAL_INDEX_PATH", "")
