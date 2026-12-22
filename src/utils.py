import functools
import os
import re

import psycopg
import psycopg_pool
from dotenv import load_dotenv
from psycopg.types.numeric import NumericBinaryLoader, NumericLoader
from qdrant_client import QdrantClient
import redis

load_dotenv()

# The below code handles converting NUMERIC to float or int.
# See https://www.psycopg.org/docs/usage.html#numbers-adaptation


def normalize_numeric(value):
    return int(value) if value == value.to_integral_value() else float(value)


class IntOrFloatNumericLoader(NumericLoader):
    def load(self, data):
        return normalize_numeric(super().load(data))


class IntOrFloatNumericBinaryLoader(NumericBinaryLoader):
    def load(self, data):
        return normalize_numeric(super().load(data))


@functools.lru_cache
def get_db_connection_pool(autocommit=False, username=None, password=None):
    psycopg.adapters.register_loader("numeric", IntOrFloatNumericLoader)
    psycopg.adapters.register_loader("numeric", IntOrFloatNumericBinaryLoader)

    connection_string = os.environ["NEON_CONNECTION_STRING"]
    if username and password:
        connection_string = re.sub(
            r"://[^:@/]+:[^@]+@",
            lambda _: f"://{username}:{password}@",
            os.environ["NEON_CONNECTION_STRING"],
            count=1,
        )

    return psycopg_pool.ConnectionPool(
        conninfo=connection_string,
        min_size=1,
        max_size=10,
        kwargs={"autocommit": autocommit},
    )


@functools.lru_cache
def get_redis_connection_pool():
    try:
        return redis.ConnectionPool(
            host=os.environ["REDIS_HOST"],
            port=6379,
            password=os.environ["REDIS_PASSWORD"],
            max_connections=10,
            socket_connect_timeout=3,
            socket_timeout=3,
            health_check_interval=30,
        )

    except Exception as e:
        print(f"Error creating Redis connection pool: {e}")
        raise


@functools.lru_cache
def get_qdrant_client():
    try:
        return QdrantClient(
            url=os.environ["QDRANT_ENDPOINT"],
            api_key=os.environ["QDRANT_API_KEY"],
            cloud_inference=True,
        )
    except Exception as e:
        print(f"Error while creating a qdrant client: {e}")
        raise
