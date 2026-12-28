"""Remote inventory and change cursors. The download/index manifest is independent."""
import hashlib
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit


def require(condition):
    if not condition:
        raise RuntimeError("The cloud provider returned an incomplete file list")


def entries(page, key):
    rows = page.get(key)
    require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows))
    return rows


def token(value):
    require(isinstance(value, str) and value.strip())
    return value


def digest(state):
    return hashlib.sha256(json.dumps(state, separators=(",", ":")).encode()).hexdigest()


def refresh(path, provider, connection, folder, read):
    """Only publish a complete snapshot. A failed transfer can retry from this snapshot."""
    account = connection.get("account") or {}
    scope = [1, provider, connection.get("id"), account.get("id") or account.get("account_id")
             or account.get("email"), folder]
    previous = saved_digest = None
    if path:
        try:
            cached = json.loads(Path(path).read_bytes())
            state = cached["state"]
            if cached["digest"] == digest(state) and state["scope"] == scope:
                previous = state
                saved_digest = cached["digest"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    try:
        state, files = read(previous)
    except RuntimeError as error:
        # The old inventory remains intact until a fresh enumeration finishes.
        status = getattr(error, "status_code", None)
        reset = (status == 410
                 or (provider == "dropbox" and status == 409 and "reset" in str(error).lower())
                 or (provider in ("onedrive", "google_drive") and status == 400))
        if not previous or not reset:
            raise
        state, files = read(None)
    state["scope"] = scope
    checksum = digest(state)
    if path and checksum != saved_digest:
        folder_path = Path(path).parent
        folder_path.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder_path)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"state": state, "digest": checksum}, stream, separators=(",", ":"))
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
    return sorted(files, key=lambda item: item["relative_path"].lower())


def name_of(item):
    name = token(item.get("name")).strip()
    require(name not in (".", "..") and not any(ch in name for ch in ("/", "\\", "\0")))
    return name


def ignored(name):
    return name.startswith("._") or name == ".pdfsearchengine"


def pdf(item, etag, ctag, modified):
    return dict(remote_item_id=token(item.get("id")), title=name_of(item), size=item.get("size"),
                etag=item.get(etag), ctag=item.get(ctag), last_modified_at=item.get(modified))


def located(item, folder, relative):
    return dict(item, relative_path=relative, remote_path="/".join(filter(None, (folder, relative))))


def tree_files(state, folder, removed=()):
    """Reconstruct paths by stable ID, including unchanged children of renamed folders."""
    root, nodes = state["root"], state["nodes"]
    paths = {root: ""}
    visiting = set()

    def path(key):
        if key in paths:
            return paths[key]
        if key in removed:
            return None
        require(key in nodes and key not in visiting)
        visiting.add(key)
        node = nodes[key]
        parent = node["parent"]
        require(parent not in nodes or "pdf" not in nodes[parent])
        base = path(parent)
        visiting.remove(key)
        paths[key] = None if base is None else "/".join(filter(None, (base, node["name"])))
        return paths[key]

    files = []
    for key, node in list(nodes.items()):
        relative = path(key)
        if relative is None:
            paths[key] = None
            del nodes[key]
        elif "pdf" in node and not any(ignored(part) for part in relative.split("/")):
            files.append(located(node["pdf"], folder, relative))
    return state, files


def graph_link(url):
    # Both continuation links and persisted cursors are used with a bearer token.
    parsed = urlsplit(token(url))
    require(url.startswith("https://graph.microsoft.com/v1.0/") and not parsed.fragment
            and not any(ch.isspace() for ch in url))
    return url


def onedrive(previous, folder, root, get):
    state = previous if previous and previous["root"] == root else {"root": root, "nodes": {}}
    nodes, removed, seen = state["nodes"], set(), set()
    endpoint = (graph_link(state["cursor"]) if "cursor" in state else
                "/me/drive/items/" + quote(root, safe="") + "/delta"
                "?$select=id,name,file,folder,deleted,parentReference,eTag,cTag,size,lastModifiedDateTime,"
                "package,remoteItem&$top=999")
    while True:
        require(endpoint not in seen)
        seen.add(endpoint)
        page = get(endpoint)
        for item in entries(page, "value"):
            key = token(item.get("id"))
            if key == root:
                require("deleted" not in item and isinstance(item.get("folder"), dict))
                continue
            nodes.pop(key, None)
            removed.discard(key)
            if "deleted" in item:
                require(isinstance(item["deleted"], dict))
                removed.add(key)
                continue
            name = name_of(item)
            parent = item.get("parentReference")
            require(isinstance(parent, dict))
            node = {"parent": token(parent.get("id")), "name": name}
            if isinstance(item.get("folder"), dict):
                nodes[key] = node
            elif isinstance(item.get("file"), dict):
                if name.lower().endswith(".pdf"):
                    node["pdf"] = pdf(item, "eTag", "cTag", "lastModifiedDateTime")
                    nodes[key] = node
            else:
                require(any(isinstance(item.get(k), dict) for k in ("remoteItem", "package")))
        if "@odata.nextLink" not in page:
            state["cursor"] = graph_link(page.get("@odata.deltaLink"))
            return tree_files(state, folder, removed)
        require("@odata.deltaLink" not in page)
        endpoint = graph_link(page["@odata.nextLink"])


GOOGLE_FOLDER = "application/vnd.google-apps.folder"


def google_drive(previous, folder, root, get, children):
    # Acquire the token before listing. Replay concurrent changes on this first run too.
    if not previous or previous["root"] != root:
        cursor = token(get("/changes/startPageToken", {}).get("startPageToken"))
        state = {"root": root, "cursor": cursor, "nodes": {}}
    else:
        state = previous
    nodes = state["nodes"]

    def put(item, parent):
        key, name, mime = token(item.get("id")), name_of(item), token(item.get("mimeType"))
        node = {"parent": parent, "name": name}
        if mime == GOOGLE_FOLDER:
            nodes[key] = node
        elif mime == "application/pdf" or name.lower().endswith(".pdf"):
            node["pdf"] = pdf(item, "md5Checksum", "version", "modifiedTime")
            nodes[key] = node
        else:
            nodes.pop(key, None)

    def scan(parent):
        pending, visited = [parent], set()
        while pending:
            current = pending.pop()
            require(current not in visited)
            visited.add(current)
            try:
                listing = children(current)
            except RuntimeError as error:
                # A concurrent deletion may also have removed the parent. Walk
                # upwards until a surviving parent confirms which subtree left.
                if getattr(error, "status_code", None) != 404:
                    raise
                missing = current
                while missing != parent:
                    ancestor = nodes[missing]["parent"]
                    try:
                        siblings = children(ancestor)
                    except RuntimeError as parent_error:
                        if getattr(parent_error, "status_code", None) != 404:
                            raise
                        missing = ancestor
                        continue
                    if any(row.get("id") == missing for row in siblings):
                        raise
                    removed.add(missing)
                    nodes.pop(missing)
                    break
                else:
                    raise
                continue
            for item in listing:
                put(item, current)
                if item["mimeType"] == GOOGLE_FOLDER:
                    pending.append(item["id"])

    removed = set()
    if state is not previous:
        scan(root)
    changes, seen = {}, set()
    cursor = state["cursor"]
    while True:
        require(cursor not in seen)
        seen.add(cursor)
        page = get("/changes", {
            "pageToken": cursor, "spaces": "drive", "pageSize": 1000, "includeRemoved": "true",
            "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            "fields": "nextPageToken,newStartPageToken,changes(changeType,removed,fileId,file("
                      "id,name,parents,trashed,mimeType,size,md5Checksum,modifiedTime,version))",
        })
        for change in entries(page, "changes"):
            if change.get("changeType") == "drive":
                continue
            require(isinstance(change.get("removed", False), bool))
            changes[token(change.get("fileId"))] = change
        if "nextPageToken" not in page:
            state["cursor"] = token(page.get("newStartPageToken"))
            break
        cursor = token(page["nextPageToken"])

    # Changes are account-wide and children may precede parents. Resolve membership
    # before retaining any data. A moved-in folder may have no events for its children.
    incoming = {}
    for key, change in changes.items():
        item = change.get("file")
        if change.get("removed") is not True:
            require(isinstance(item, dict) and item.get("id") == key)
            require(isinstance(item.get("trashed", False), bool))
        if key == root:
            require(not change.get("removed") and not item.get("trashed"))
            continue
        if change.get("removed") or item.get("trashed"):
            removed.add(key)
        else:
            parents = item.get("parents", [])
            require(isinstance(parents, list))
            require(parents or key not in nodes)
            if not parents:
                continue
            else:
                incoming[key] = (item, token(parents[0]))
    for key in removed:
        nodes.pop(key, None)
    while incoming:
        ready = [key for key, (_, parent) in incoming.items()
                 if parent == root or (parent in nodes and parent not in incoming)]
        if not ready:
            # Unknown parents are outside the configured subtree.
            for key in incoming:
                nodes.pop(key, None)
                removed.add(key)
            break
        for key in ready:
            item, parent = incoming.pop(key)
            moved_in = key not in nodes and item.get("mimeType") == GOOGLE_FOLDER
            removed.discard(key)
            put(item, parent)
            if moved_in:
                scan(key)
    return tree_files(state, folder, removed)


def dropbox(previous, folder, post):
    state = previous or {"files": {}}
    files, seen = state["files"], set()
    cursor = state.get("cursor")
    prefix = "/" + folder + "/" if folder else "/"
    while True:
        require(cursor not in seen)
        seen.add(cursor)
        if cursor:
            page = post("/files/list_folder/continue", {"cursor": cursor})
        else:
            page = post("/files/list_folder", {
                "path": prefix[:-1], "recursive": True, "include_deleted": True,
                "include_mounted_folders": True, "include_non_downloadable_files": False,
            })
        for item in entries(page, "entries"):
            kind = item.get(".tag")
            require(kind in ("file", "folder", "deleted"))
            path = token(item.get("path_display") or item.get("path_lower"))
            require(path.lower().startswith(prefix.lower()))
            relative = path[len(prefix):]
            parts = relative.split("/")
            require(all(part and part.strip() == part and part not in (".", "..")
                        and "\\" not in part and "\0" not in part for part in parts))
            key = relative.lower()
            files.pop(key, None)
            if kind == "deleted":
                for child in list(files):
                    if child.startswith(key + "/"):
                        del files[child]
            elif kind == "file" and key.endswith(".pdf") and not any(map(ignored, parts)):
                entry = pdf(item, "content_hash", "rev", "server_modified")
                require(entry["title"] == parts[-1] or not item.get("path_display"))
                entry["last_modified_at"] = entry["last_modified_at"] or item.get("client_modified")
                files[key] = located(entry, folder, relative)
        cursor = token(page.get("cursor"))
        if page.get("has_more") is False:
            state["cursor"] = cursor
            return state, list(files.values())
        require(page.get("has_more") is True)
