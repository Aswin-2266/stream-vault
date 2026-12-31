import re
import datetime
import secrets
import certifi
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument, UpdateOne
import config
from bot.utils.titles import parse_file_name

MEDIA_FOLDER = "media_folder"
# Files that can be played at any time: kept in Telegram, or in the server's media folder.
_AVAILABLE = {"$or": [{"file_id": {"$exists": True, "$nin": ["", None]}}, {"source": MEDIA_FOLDER}]}

def _details_from_name(file_name: str) -> dict:
    parsed = parse_file_name(file_name)
    return {k: parsed[k] for k in ("title", "title_keys", "year", "languages")}

class Database:
    def __init__(self):
        self._client = None
        self._db = None
        self._files = None
        self._queue = None
        self._error_logs = None
        self._system_logs = None
        self._watches = None
        self._subtitles = None

    def connect(self):
        if not config.MONGO_URI:
            print("[!] Database: MONGO_URI is not provided. Database functionality disabled.")
            return
        try:
            self._client = AsyncIOMotorClient(config.MONGO_URI, tlsCAFile=certifi.where())
            self._db = self._client[config.DATABASE_NAME]
            self._files = self._db["files"]
            self._queue = self._db["leech_queue"]
            self._error_logs = self._db["error_logs"]
            self._system_logs = self._db["system_logs"]
            self._watches = self._db["watches"]
            self._subtitles = self._db["subtitles"]
            print("[+] Database: Connected successfully to MongoDB Atlas.")
        except Exception as e:
            print(f"[!] Database Connection Error: {e}")

    async def init_indexes(self):
        """Initializes TTL indexes (7 days) for logs, and the lookup indexes for files"""
        if self._db is None:
            return
        try:
            # 7 days in seconds: 7 * 24 * 3600 = 604800
            if self._error_logs is not None:
                await self._error_logs.create_index([("created_at", 1)], expireAfterSeconds=604800)
            if self._system_logs is not None:
                await self._system_logs.create_index([("created_at", 1)], expireAfterSeconds=604800)
        except Exception as e:
            print(f"[!] Warning: Could not initialize log TTL indexes: {e}")
        for field in ("unique_id", "file_id", "title_keys", "tmdb_id"):
            try:
                await self._files.create_index(field)
            except Exception as e:
                print(f"[!] Warning: Could not index files by {field}: {e}")
        try:
            await self._watches.create_index("token", unique=True)
            await self._watches.create_index([("user_id", 1), ("unique_id", 1)], unique=True)
            await self._subtitles.create_index("unique_id")
        except Exception as e:
            print(f"[!] Warning: Could not index watch history: {e}")

    async def save_file(self, file_info: dict) -> bool:
        """
        Saves or updates a file metadata record.
        Deduplicates based on unique_id.
        """
        if self._files is None:
            return False

        unique_id = file_info.get("unique_id")
        if not unique_id:
            return False

        file_info["updated_at"] = datetime.datetime.utcnow()
        # Only for new records: saving a file again must not undo details found later.
        details = _details_from_name(file_info.get("file_name", ""))
        details = {k: v for k, v in details.items() if k not in file_info}
        await self._files.update_one(
            {"unique_id": unique_id},
            {"$set": file_info, "$setOnInsert": details},
            upsert=True
        )
        return True

    async def search_files(self, query: str, limit: int = 15) -> list:
        """
        Search files using case-insensitive regex matching each word in the query.
        """
        if self._files is None:
            return []

        # Clean search query and split into word tokens
        tokens = query.strip().split()
        if not tokens:
            return []

        # Create regex pattern matching all tokens in any order
        # e.g. "Avatar 2" -> pattern matches items containing both Avatar and 2
        # Only return files that can be played at any time
        regex_pattern = "".join([f"(?=.*{re.escape(token)})" for token in tokens])
        search_filter = {
            "file_name": {"$regex": regex_pattern, "$options": "i"},
            **_AVAILABLE
        }

        cursor = self._files.find(search_filter).limit(limit)
        results = []
        async for doc in cursor:
            # Convert ObjectId to string for easy serialization
            doc["_id"] = str(doc["_id"])
            results.append(doc)
        return results

    async def add_missing_titles(self) -> int:
        """Fills in title, year and languages for records saved before library search existed."""
        if self._files is None:
            return 0
        updates = []
        async for doc in self._files.find({"title_keys": {"$exists": False}}, {"file_name": 1}):
            details = _details_from_name(doc.get("file_name") or "")
            updates.append(UpdateOne({"_id": doc["_id"]}, {"$set": details}))
        if updates:
            await self._files.bulk_write(updates, ordered=False)
        return len(updates)

    async def find_files(self, query: dict, limit: int = 200) -> list[dict]:
        """Files matching a MongoDB filter that can be played at any time."""
        if self._files is None:
            return []
        cursor = self._files.find({**query, **_AVAILABLE}).limit(limit)
        return [{**doc, "_id": str(doc["_id"])} async for doc in cursor]

    async def distinct_title_keys(self) -> list[str]:
        """Every known title, used to correct misspelt searches."""
        if self._files is None:
            return []
        return [key for key in await self._files.distinct("title_keys") if key]

    async def files_without_details(self, version: int) -> list[dict]:
        """Stored files whose film details are missing or were made by an older version."""
        return await self.find_files({"metadata_version": {"$ne": version}}, limit=0)

    async def set_file_details(self, unique_id: str, details: dict) -> None:
        if self._files is not None:
            await self._files.update_one({"unique_id": unique_id}, {"$set": details})

    async def media_folder_files(self) -> list[dict]:
        if self._files is None:
            return []
        return [doc async for doc in self._files.find({"source": MEDIA_FOLDER})]

    async def remove_media_folder_files(self, unique_ids: list[str]) -> None:
        if self._files is not None:
            await self._files.delete_many({"source": MEDIA_FOLDER, "unique_id": {"$in": unique_ids}})

    async def start_watch(self, user_id: int, unique_id: str) -> str | None:
        """The token of one person's player for one file. It stays the same every time."""
        if self._watches is None:
            return None
        watch = await self._watches.find_one_and_update(
            {"user_id": user_id, "unique_id": unique_id},
            {"$setOnInsert": {"token": secrets.token_urlsafe(16)}},
            upsert=True, return_document=ReturnDocument.AFTER
        )
        return watch["token"]

    async def get_watch(self, token: str) -> dict | None:
        return await self._watches.find_one({"token": token}) if self._watches is not None else None

    async def save_progress(self, token: str, position: float, duration: float, finished: bool) -> None:
        if self._watches is not None:
            await self._watches.update_one({"token": token}, {"$set": {
                "position": position, "duration": duration, "finished": finished,
                "watched_at": datetime.datetime.utcnow()
            }})

    async def list_watches(self, user_id: int, finished: bool | None, limit: int) -> list[tuple[dict, dict]]:
        """(watch, file) pairs this person has played, most recent first."""
        if self._watches is None:
            return []
        query = {"user_id": user_id, "watched_at": {"$exists": True}}
        if finished is not None:
            query["finished"] = finished
        watches = [w async for w in self._watches.find(query).sort("watched_at", -1).limit(limit)]
        ids = [w["unique_id"] for w in watches]
        files = {d["unique_id"]: d async for d in self._files.find({"unique_id": {"$in": ids}})}
        return [(w, files[w["unique_id"]]) for w in watches if w["unique_id"] in files]

    async def add_subtitle(self, unique_id: str, item: dict) -> None:
        """Stores a subtitle track, replacing an earlier one in the same language."""
        if self._subtitles is not None:
            await self._subtitles.update_one(
                {"unique_id": unique_id, "code": item["code"]}, {"$set": item}, upsert=True
            )

    async def get_subtitles(self, unique_id: str) -> list[dict]:
        if self._subtitles is None:
            return []
        return [item async for item in self._subtitles.find({"unique_id": unique_id}).sort("label", 1)]

    async def get_file_by_id(self, file_id: str) -> dict:
        """Fetch a single file document by its Telegram file_id or unique_id"""
        if self._files is None:
            return None
        return await self._files.find_one({"$or": [{"file_id": file_id}, {"unique_id": file_id}]})

    async def clear_local_path(self, unique_id: str) -> bool:
        """Removes local_path from a file document after local cache deletion."""
        if self._files is None or not unique_id:
            return False
        res = await self._files.update_one(
            {"unique_id": unique_id},
            {"$unset": {"local_path": ""}, "$set": {"updated_at": datetime.datetime.utcnow()}}
        )
        return res.modified_count > 0

    async def count_files(self) -> int:
        """Total number of indexed files"""
        if self._files is None:
            return 0
        return await self._files.count_documents({})

    async def add_to_queue(self, task: dict) -> str:
        """Add a download task to the cloud leech queue"""
        if self._queue is None:
            return ""
        task["status"] = task.get("status", "queued")
        task["created_at"] = datetime.datetime.utcnow()
        res = await self._queue.insert_one(task)
        return str(res.inserted_id)

    async def get_pending_queue_tasks(self, limit: int = 10) -> list:
        """Fetch pending tasks for the Google Colab or cloud worker"""
        if self._queue is None:
            return []
        cursor = self._queue.find({"status": "queued"}).sort("created_at", 1).limit(limit)
        tasks = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            tasks.append(doc)
        return tasks

    async def update_queue_status(self, task_id: str, status: str, error: str = None) -> bool:
        """Update status of a queue task"""
        if self._queue is None:
            return False
        from bson import ObjectId
        update_doc = {
            "status": status,
            "updated_at": datetime.datetime.utcnow()
        }
        if error:
            update_doc["error"] = error
        await self._queue.update_one({"_id": ObjectId(task_id)}, {"$set": update_doc})
        return True

    async def log_error(self, level: str, module: str, message: str, traceback: str = None, context: dict = None, source: str = "main_bot") -> str:
        """Stores a warning or error in the dedicated error_logs collection"""
        if self._error_logs is None:
            return ""
        doc = {
            "level": level.upper(),
            "source": source,
            "module": module,
            "message": message,
            "traceback": traceback,
            "context": context or {},
            "created_at": datetime.datetime.utcnow()
        }
        try:
            res = await self._error_logs.insert_one(doc)
            return str(res.inserted_id)
        except Exception:
            return ""

    async def log_system(self, level: str, module: str, message: str, context: dict = None, source: str = "main_bot") -> str:
        """Stores an operational event in the dedicated system_logs collection"""
        if self._system_logs is None:
            return ""
        doc = {
            "level": level.upper(),
            "source": source,
            "module": module,
            "message": message,
            "context": context or {},
            "created_at": datetime.datetime.utcnow()
        }
        try:
            res = await self._system_logs.insert_one(doc)
            return str(res.inserted_id)
        except Exception:
            return ""

    async def get_recent_errors(self, limit: int = 5) -> list[dict]:
        """Fetches the most recent error logs sorted descending by time"""
        if self._error_logs is None:
            return []
        cursor = self._error_logs.find().sort("created_at", -1).limit(limit)
        results = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            results.append(doc)
        return results

    async def get_recent_system_logs(self, limit: int = 5) -> list[dict]:
        """Fetches the most recent system operational logs sorted descending by time"""
        if self._system_logs is None:
            return []
        cursor = self._system_logs.find().sort("created_at", -1).limit(limit)
        results = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            results.append(doc)
        return results

    async def clear_error_logs(self) -> int:
        """Clears all documents from the error_logs collection"""
        if self._error_logs is None:
            return 0
        res = await self._error_logs.delete_many({})
        return res.deleted_count

# Global singleton
db = Database()
