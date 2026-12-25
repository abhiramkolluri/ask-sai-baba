"""In-memory stand-in for groups.DatabaseRepo, shared by the group tests."""
import uuid


class FakeRepo:
    def __init__(self):
        self.data = {}

    def insert(self, coll, props):
        oid = str(uuid.uuid4())
        self.data.setdefault(coll, {})[oid] = {k: v for k, v in props.items() if k != "id"}
        return oid

    def update(self, coll, oid, props):
        self.data[coll][oid].update(props)

    def delete(self, coll, oid):
        self.data[coll].pop(oid, None)

    def get(self, coll, oid):
        row = self.data.get(coll, {}).get(oid)
        return {"id": oid, **row} if row else None

    def find(self, coll, sort_desc=None, limit=1000, **eq):
        rows = [{"id": k, **v} for k, v in self.data.get(coll, {}).items()
                if all(v.get(a) == b for a, b in eq.items())]
        if sort_desc:
            rows.sort(key=lambda r: r.get(sort_desc), reverse=True)
        return rows[:limit]
