from qdrant_client import QdrantClient
from qdrant_client.http.models import Distance, VectorParams
from config import settings

client = QdrantClient(
    url=settings.qdrant_host,
    api_key=settings.qdrant_api_key or None,
    timeout=5.0,
    check_compatibility=False,
)

COLLECTION_NAME = settings.qdrant_collection

def setup_qdrant(recreate: bool = False):
    try:
        exists = client.collection_exists(COLLECTION_NAME)
        if exists and recreate:
            client.delete_collection(COLLECTION_NAME)
            exists = False

        if not exists:
            client.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=VectorParams(
                    size=settings.embedding_dim,
                    distance=Distance.COSINE,
                )
            )
            print(f"✅ Qdrant collection '{COLLECTION_NAME}' created (dim={settings.embedding_dim}).")
        else:
            info = client.get_collection(COLLECTION_NAME)
            vec_cfg = getattr(info.config.params, "vectors", None)
            existing_size = getattr(vec_cfg, "size", None)
            if existing_size and existing_size != settings.embedding_dim:
                print(
                    f"⚠️ Qdrant collection '{COLLECTION_NAME}' has vector dim={existing_size}, "
                    f"expected {settings.embedding_dim}. Run `python ingest_resumes.py --recreate` to re-index."
                )
            else:
                print(f"✅ Qdrant collection '{COLLECTION_NAME}' already exists.")
    except Exception as e:
        print(f"⚠️ Could not connect to Qdrant at {settings.qdrant_host}: {e}")
