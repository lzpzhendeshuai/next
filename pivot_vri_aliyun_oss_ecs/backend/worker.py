# -*- coding: utf-8 -*-
from redis import Redis
from rq import Worker, Queue
from config import settings

if __name__ == "__main__":
    conn = Redis.from_url(settings.redis_url)
    worker = Worker([Queue("vri", connection=conn)], connection=conn)
    worker.work()
