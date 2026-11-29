"""Worker journal format shared with the offline migration."""
import hashlib
import json


def journal_name(job):
    return hashlib.sha256(json.dumps(job).encode()).hexdigest() + ".json"


def parse_journal(raw):
    record = json.loads(raw)
    if not isinstance(record, dict) or ("commits" in record and not isinstance(record["commits"], list)):
        raise ValueError("Invalid shepherd journal")
    return record
