import sys
import os

# Add project root to python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from redis import Redis
from rq import Queue, SimpleWorker
from app.config import settings

def main():
    print(f"Connecting to Redis at: {settings.redis_url}")
    print(f"Listening on queue: {settings.ingestion_queue_name}")
    
    redis_conn = Redis.from_url(settings.redis_url)
    queue = Queue(settings.ingestion_queue_name, connection=redis_conn)
    
    # Use SimpleWorker instead of the default Worker to prevent fork/segmentation faults
    # (specifically related to ONNX/FastEmbed fork safety on macOS)
    worker = SimpleWorker([queue], connection=redis_conn)
    worker.work()

if __name__ == "__main__":
    main()
