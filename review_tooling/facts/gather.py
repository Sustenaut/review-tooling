"""Compose and sign the facts registry into corpus/objects/, keeping what is there.

Run on the laptop that holds the signing key:

    make gather                       # or: python -m review_tooling.facts gather
    PUB=path/to/pub make gather       # use a pub already built; skips `make pub`

The key's secret is read from $FACTS_KEY (default
~/.config/sustenaut/facts-signing.key) and never written into the
repository; corpus/key names the key object, which is public and kept in
corpus/objects/ with the rest. The first gather, with no key yet, makes one
and saves its secret there.

Signed objects are permanent, and a later pub may write different bytes for
the same input, so a gather never re-mints what is already published. The
rules, each tested in tests/test_facts.py:

1. Every registry item has an input: what it would be composed from, with
   the local ids it names replaced by the identifiers they became. The
   input's digest, and the object it became, are recorded in
   corpus/gathered.json.
2. An item whose input is unchanged keeps its object, whatever pub runs:
   nothing is composed for it, so moving the pin changes nothing.
3. An item whose input changed is composed again and the new object
   supersedes the old (`supersedes`, authored by the same key), so the
   lineage holds and `pub get` reads its head. An item citing it changes
   input too, and is revised in turn.
4. An item gone from the registry, or a fact's open note removed, is
   withdrawn with `retracts`; nothing is deleted.
5. Objects are only ever added to corpus/objects/.

`python -m review_tooling.facts check` tests the same rules without pub or the key,
which is how CI catches a registry edit nobody gathered, or an object
nobody's registry explains.
"""

from __future__ import annotations

import base64
import datetime as dt
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from review_tooling import progress
from review_tooling.facts import OBJECTS, REGISTRY, ROOT, STORAGE, registry

KEY_ID = ROOT / "corpus" / "key"
GATHERED = ROOT / "corpus" / "gathered.json"
KEY_LABEL = "Sustenaut facts"
PURPOSE = "authored"
UNIT_KIND = {"m2": "k.area", "har": "k.area", "A": "k.current", "mm": "k.length", "m": "k.length",
             "[EUR]": "k.price"}


class GatherError(RuntimeError):
    pass


# An object's file is its identifier with `_` for `:`. The digest's algorithm is in the
# name: sha2-256 (52 base32 characters) for most objects, sha2-384 (77) for those
# publet-cli v0.6.0 and later make, such as attestations and ML-DSA-87 keys.
OBJECT_NAME = re.compile(r"pub_sha2-(256|384)_([a-z2-7]+)\.cbor")
HASHES = {"256": hashlib.sha256, "384": hashlib.sha384}
DIGEST_LENGTH = {"256": 52, "384": 77}
SHA256 = re.compile(r"[0-9a-f]{64}")
# An object's identifier, as pub-store takes one with --name.
OBJECT_ID = re.compile(r"pub:sha2-(?:256|384):[a-z2-7]{52,77}")


# --- inputs and digests: pure, and the same in `check` -----------------------


def resolve(value, cids: dict[str, str]):
    """Replace the registry's local ids with CIDs wherever a CID belongs."""
    if isinstance(value, str):
        return cids.get(value, value)
    if isinstance(value, list):
        return [resolve(v, cids) for v in value]
    if isinstance(value, dict):
        return {k: resolve(v, cids) for k, v in value.items()}
    return value


@dataclass
class Item:
    """One thing gather composes: its id, what it is, and what it is made of."""

    id: str
    kind: str          # define | procedure | fact | open
    payload: dict
    refs: list[str] = field(default_factory=list)

    def input(self, cids: dict[str, str]) -> dict:
        return {"kind": self.kind, **resolve(self.payload, {r: cids[r] for r in self.refs if r in cids})}

    def digest(self, cids: dict[str, str]) -> str:
        text = json.dumps(self.input(cids), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def items(reg: dict) -> list[Item]:
    """Every item the registry gathers into, in an order that composes each
    after what it cites. A location stays latitude and longitude here, so
    the digest does not depend on the H3 library; compose makes the cell."""
    out: list[Item] = []
    pdc = {d["id"]: d["defines"]["pdc"] for d in reg["definitions"] if d["defines"]["sort"] == "concept"}
    ids = {d["id"] for d in reg["definitions"]}
    for d in reg["definitions"]:
        deps = d.get("depends", [])
        out.append(Item(d["id"], "define", {"content": d["content"], "defines": d["defines"], "depends": deps},
                        deps + [v for v in json.dumps(d["defines"]).split('"') if v in ids]))
    for p in reg["procedures"]:
        out.append(Item(p["id"], "procedure", {"class": p["class"], "content": p["content"]}))
    for s in reg["singulars"]:
        defines = {"sort": "singular", "name": s["name"], "class": pdc[s["class"]]}
        refs = list(s.get("depends", []))
        if s.get("part_of"):
            defines["part_of"] = s["part_of"]
            refs.append(s["part_of"])
        if s.get("location"):
            loc = s["location"]
            defines["location"] = {"lat": loc["lat"], "lng": loc["lng"],
                                   "resolution": loc.get("resolution", reg["h3_resolution"])}
        out.append(Item(s["id"], "define", {"content": s["content"], "defines": defines,
                                            "depends": s.get("depends", [])}, refs))
    for f in reg["facts"]:
        column = {"name": "value", "unit": f["unit"], "kind": UNIT_KIND[f["unit"]], "concept": pdc[f["concept"]]}
        refs = [UNIT_KIND[f["unit"]], f["about"], f["method"], "ucum", f["concept"], *f.get("statements", [])]
        if f["unit"] == "[EUR]":
            column["unit_defs"] = {"[EUR]": "eur"}
            refs.append("eur")
        value = f["value"]
        if f.get("measure"):
            column["measure"] = f["measure"]
            refs.append(f["measure"])
            value = value if isinstance(value, dict) else {"value": value}
        out.append(Item(f["id"], "fact", {
            "content": f["content"], "method": f["method"], "depends": ["ucum", f["concept"]],
            "statements": f.get("statements", []), "sources": f.get("sources", []),
            "data": {"columns": [{"name": "about"}, column], "rows": [[f["about"], value]]}}, refs))
        for n, note in enumerate(f.get("open", [])):
            out.append(Item(f"{f['id']}#open{n}", "open", {"target": f["id"], "note": note}, [f["id"]]))
    return out


def cid_of(data: bytes, bits: str = "256") -> str:
    """The identifier of `data` by sha2-`bits` (256, the default, or 384)."""
    digest = base64.b32encode(HASHES[bits](data).digest()).decode().lower().rstrip("=")
    return f"pub:sha2-{bits}:{digest}"


def algorithm(name: str) -> str:
    """The sha2 width an object's file name gives (256 or 384). Anything but an
    object's name is refused, so a record can't reach another address or file."""
    found = OBJECT_NAME.fullmatch(name)
    if not found or len(found[2]) != DIGEST_LENGTH[found[1]]:
        raise GatherError(f"{name!r} is not an object's name")
    return found[1]


def matches(name: str, data: bytes) -> bool:
    """Whether `data` hashes to `name` by the algorithm the name gives."""
    return filename(cid_of(data, algorithm(name))) == name


def storage_sha256(data: bytes) -> str:
    """The address storage gives a file: the SHA-256 of its bytes, whatever names it."""
    return hashlib.sha256(data).hexdigest()


def filename(cid: str) -> str:
    return cid.replace(":", "_") + ".cbor"


def storage_id(name: str, gathered: dict | None = None) -> str:
    """The SHA-256 storage names an object's file by: the one the record keeps for it
    (gathered["storage"], written by each gather). A record from before that, which
    lists only sha2-256 objects, has it in the name, as those identifiers are the
    SHA-256 of the bytes; a sha2-384 name says nothing of it, so one unrecorded is refused."""
    bits = algorithm(name)
    recorded = (gathered or {}).get("storage", {}).get(name)
    if recorded is not None:
        if not SHA256.fullmatch(recorded):
            raise GatherError(f"{name}: the recorded storage address {recorded!r} is not a SHA-256")
        return recorded
    if bits != "256":
        raise GatherError(f"{name}: no storage address recorded, and a sha2-{bits} name does not give one")
    digest = OBJECT_NAME.fullmatch(name)[2].upper()
    return base64.b32decode(digest + "=" * (-len(digest) % 8)).hex()


def object_url(sha256: str, name: str) -> str:
    """Where storage serves an object: its address and its name, each quoted as one
    path segment. Both are checked before this (storage_id, algorithm), so quoting
    changes nothing for them; it only makes sure neither can be read as more path."""
    return f"{STORAGE}/f/{urllib.parse.quote(sha256, safe='')}/{urllib.parse.quote(name, safe='')}"


def addresses(names, objects: Path) -> dict[str, str]:
    """The storage address of each named object held in `objects`, from its bytes."""
    return {name: storage_sha256((objects / name).read_bytes()) for name in sorted(names)
            if (objects / name).exists()}


def fetch(gathered: dict, into: Path | None = None) -> None:
    """Every recorded object not in the local copy, from the private `facts` tenant.
    Each is checked against its name, so storage can't change what was signed."""
    from review_tooling import sources  # noqa: PLC0415 (sources imports this package)

    into = OBJECTS if into is None else into
    into.mkdir(parents=True, exist_ok=True)
    missing = [n for n in gathered["objects"] if not (into / n).exists()]
    steps = progress.Steps("fetching objects from storage", len(missing))
    for name in gathered["objects"]:
        sha256 = storage_id(name, gathered)
        target = into / name  # algorithm() above refused anything but an object's name
        if target.exists():
            continue
        request = urllib.request.Request(object_url(sha256, name), headers={
            "User-Agent": "sustenaut-sources", "Authorization": f"Bearer {sources.token()}"})
        with urllib.request.urlopen(request) as r:  # noqa: S310 (our own storage)
            data = r.read()
        if not matches(name, data):
            raise GatherError(f"{name}: what storage holds does not hash to its name")
        if storage_sha256(data) != sha256:
            raise GatherError(f"{name}: what storage holds is not at its address {sha256}")
        target.write_bytes(data)
        steps.tick()


def upload(gathered: dict | None = None, objects: Path | None = None) -> int:
    """Every recorded object to the `facts` tenant, kept. A file's address is its
    SHA-256, so uploading one again changes nothing."""
    from review_tooling import sources  # noqa: PLC0415 (sources imports this package)
    from review_tooling.sources.upload import post  # noqa: PLC0415

    gathered = load_gathered() if gathered is None else gathered
    objects = OBJECTS if objects is None else objects
    steps = progress.Steps("uploading objects to storage", len(gathered["objects"]))
    for name in gathered["objects"]:
        algorithm(name)
        data = (objects / name).read_bytes()
        sha256 = storage_sha256(data)
        answer = post(name, data, "publet object", sources.token(), f"{STORAGE}/files")
        if answer["id"] != sha256:
            raise GatherError(f"{name}: storage named it {answer['id']}, not {sha256}")
        steps.tick()
    return len(gathered["objects"])


def load_gathered(path: Path | None = None) -> dict:
    path = GATHERED if path is None else path
    if path.exists():
        return json.loads(path.read_text())
    return {"items": {}, "objects": []}


@dataclass
class Plan:
    keep: list[str]
    compose: list[str]       # new items
    revise: list[str]        # changed items: composed again, superseding the old
    retract: list[str]       # recorded items the registry no longer has


def plan(its: list[Item], gathered: dict) -> Plan:
    """What a gather would do, decided from inputs alone: no pub involved."""
    recorded = gathered["items"]
    cids = {k: v["cid"] for k, v in recorded.items()}
    keep, compose, revise = [], [], []
    for item in its:
        before = recorded.get(item.id)
        if before and before["digest"] == item.digest(cids):
            keep.append(item.id)
            continue
        (revise if before else compose).append(item.id)
        # What cites a changed item has a changed input too, once it is
        # composed: mark the id unknown so dependents compare unequal.
        cids[item.id] = f"pending:{item.id}"
    present = {i.id for i in its}
    retract = [k for k, v in recorded.items() if k not in present and not v.get("retracted")]
    return Plan(keep, compose, revise, retract)


def check(reg: dict | None = None, gathered: dict | None = None, objects: Path | None = None) -> list[str]:
    """Problems with corpus/: what a gather would change, and files that do
    not belong. Empty means the registry, the record and the objects agree.
    Without a local copy of the objects (`fetch` makes one), only the registry and
    the record are compared."""
    reg = registry() if reg is None else reg
    gathered = load_gathered() if gathered is None else gathered
    objects = OBJECTS if objects is None else objects
    problems = []
    p = plan(items(reg), gathered)
    problems += [f"{i}: in the registry but never gathered" for i in p.compose]
    problems += [f"{i}: changed in the registry since it was gathered" for i in p.revise]
    problems += [f"{i}: gathered but gone from the registry, and not retracted" for i in p.retract]
    listed = set(gathered["objects"])
    for i, entry in gathered["items"].items():
        if filename(entry["cid"]) not in listed:
            problems.append(f"{i}: its object {entry['cid']} is not recorded")
    if not objects.is_dir():
        return problems
    files = {path.name for path in objects.glob("*.cbor")}
    problems += [f"{name}: in corpus/objects but not recorded by any gather" for name in sorted(files - listed)]
    problems += [f"{name}: recorded but missing from corpus/objects" for name in sorted(listed - files)]
    stored = gathered.get("storage", {})
    for name in sorted(files & listed):
        data = (objects / name).read_bytes()
        try:
            hashed = matches(name, data)
        except GatherError:
            hashed = False
        if not hashed:
            problems.append(f"{name}: its bytes do not hash to its name")
        elif name in stored and stored[name] != storage_sha256(data):
            problems.append(f"{name}: its recorded storage address is not the SHA-256 of its bytes")
    return problems


# --- composing: needs pub, and the key to sign -------------------------------


def pub_binary() -> str:
    built = ROOT / ".pub" / "bin" / "pub"
    return os.environ.get("PUB") or (str(built) if built.exists() else "pub")


# The pub this repository's tools need, stated once in pub-version.txt. pub
# reads the same file and refuses to run when it does not meet it (from the
# release after publet-cli v0.2.2, which added `pub require`); the Makefile
# builds that release into .pub/.
PUB_VERSION = ROOT / "pub-version.txt"


class PubVersionError(GatherError):
    """The pub found does not meet pub-version.txt."""


def pub_requirement() -> str:
    """The requirement in pub-version.txt: its first line that is not blank or a comment."""
    return next(line.strip() for line in PUB_VERSION.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#"))


def meets(version: str, requirement: str) -> bool:
    """Whether `version` meets `requirement` (`0.2.2+`, `^0.2`, or a prefix such as `0.2`), as
    pub reads them (publet_algorithms::version::satisfies)."""
    def parts(v: str) -> list[int] | None:
        try:
            return [int(p) for p in v.split(".")]
        except ValueError:
            return None
    if requirement.startswith("^"):
        have, need = parts(version), parts(requirement[1:])
        if have is None or need is None:
            return False
        fixed = next((i + 1 for i, p in enumerate(need) if p != 0), len(need))
        padded = have + [0] * len(need)
        return padded[:fixed] == need[:fixed] and have >= need
    if requirement.endswith("+"):
        have, need = parts(version), parts(requirement[:-1])
        return have is not None and need is not None and have >= need
    return not requirement or version == requirement or version.startswith(requirement + ".")


def install_hint(requirement: str) -> str:
    tag = "v" + requirement.lstrip("^").rstrip("+")
    return (f"Unset PUB so `make` builds {tag} into .pub/, or install it: cargo install --locked --git "
            f"https://github.com/Sustenaut/publet --tag {tag} publet-cli pub-store")


@functools.cache
def require_pub(pub: str) -> str:
    """`pub`, once it is known to meet pub-version.txt; PubVersionError otherwise, before any
    work starts, rather than a missing command or a changed format halfway through."""
    requirement = pub_requirement()
    try:
        out = subprocess.run([pub, "require", requirement], capture_output=True, text=True)
    except FileNotFoundError:
        raise PubVersionError(f"no pub at {pub!r}; this repository needs pub {requirement} "
                              f"(pub-version.txt). {install_hint(requirement)}") from None
    if out.returncode == 0:
        return pub
    if out.returncode == 2:
        raise PubVersionError(f"{out.stderr.strip()}\n{install_hint(requirement)}")
    # A pub from before `pub require` (publet-cli v0.2.2 and earlier): ask its version.
    shown = subprocess.run([pub, "--version"], capture_output=True, text=True).stdout.split()
    version = shown[1] if len(shown) > 1 and shown[0] == "pub" else "of an unknown version"
    if meets(version, requirement):
        return pub
    raise PubVersionError(f"{pub} is pub {version}; this repository needs pub {requirement} "
                          f"(pub-version.txt). {install_hint(requirement)}")


def store_binary(pub: str) -> str:
    beside = Path(pub).parent / "pub-store"
    return str(beside) if beside.exists() else "pub-store"


def store_add(store: str, root: Path, data: bytes, name: str | None = None) -> str:
    """Hold `data` in the workspace's store under `name`, or under the name
    pub-store gives it; the name it is held under.

    pub-store from the publet-cli release after v0.8.0 takes `--name`, and
    names what it is given unnamed by sha2-384, as pub names what it writes
    (Sustenaut/publet#184). An earlier one names everything by sha2-256 and
    refuses `--name` as a usage error (exit 2): then the object is added
    unnamed, and the caller sees the name it got."""
    base = [store, "--store=.publet/objects.redb", "add"]
    out = None
    if name is not None:
        if not OBJECT_ID.fullmatch(name):
            raise GatherError(f"{name!r} is not an object identifier")
        out = subprocess.run([*base, "--name=" + name], cwd=root, input=data, capture_output=True)
    if out is None or (out.returncode == 2 and b"usage" in out.stderr):
        out = subprocess.run(base, cwd=root, input=data, capture_output=True)
    if out.returncode != 0:
        raise GatherError(f"pub-store add: {out.stderr.decode().strip()}")
    held = out.stdout.decode().split()
    if not held:
        raise GatherError("pub-store add named nothing")
    return held[0]


def key_path() -> Path:
    return Path(os.environ.get("FACTS_KEY", Path.home() / ".config/sustenaut/facts-signing.key"))


def now() -> str:
    return os.environ.get("FACTS_NOW") or dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Workspace:
    def __init__(self, pub: str, root: Path):
        self.pub, self.root = require_pub(pub), root

    def run(self, *args: str) -> str:
        out = subprocess.run([self.pub, *args], cwd=self.root, capture_output=True, text=True)
        if out.returncode != 0:
            raise GatherError(f"pub {' '.join(args[:2])}: {out.stderr.strip()}")
        return out.stdout

    def file(self, name: str, value) -> str:
        path = self.root / name.replace("#", "_")
        path.write_text(json.dumps(value))
        return str(path)

    def become(self, key: str, secret: str | None) -> None:
        """Author as `key` from here on, signing with `secret` when given."""
        if secret is not None:
            (self.root / ".publet" / "signing.key").write_text(secret)
        config = self.root / ".publet" / "config"
        config.write_text("".join(f"author={key}\n" if line.startswith("author=") else line + "\n"
                                  for line in config.read_text().splitlines()))

    def hold(self, objects: Path) -> None:
        """Put every committed object in the workspace's store, so what is
        composed is checked against them and can supersede them."""
        store = store_binary(self.pub)
        paths = sorted(objects.glob("*.cbor"))
        steps = progress.Steps("loading objects into the workspace", len(paths))
        for path in paths:
            name = path.name.removesuffix(".cbor").replace("_", ":")
            try:
                held = store_add(store, self.root, path.read_bytes(), name)
            except GatherError as e:
                raise GatherError(f"{e} ({path.name})") from None
            if filename(held) != path.name:
                # A pub-store through publet-cli v0.8.0 names what it holds by sha2-256, so a
                # sha2-384 object would be held, and exported again, under another name.
                raise GatherError(f"pub-store add held {path.name} as {held}: this pub-store cannot "
                                  f"hold a sha2-{algorithm(path.name)} object under its own name; "
                                  f"use one from the publet-cli release after v0.8.0")
            steps.tick()


def use_key(ws: Workspace, created: str, *, sign: bool = True) -> str:
    """Make the workspace author as the facts key, making the key if none exists."""
    ws.run("init")
    secret = key_path()
    if KEY_ID.exists() and (secret.exists() or not sign):
        key = KEY_ID.read_text().strip()
        ws.become(key, secret.read_text() if sign else None)
        return key
    if KEY_ID.exists() or secret.exists():
        raise GatherError(f"{secret} and {KEY_ID} must both exist or neither: one is missing")
    out = ws.run("sign", "--generate-key", "--principal=organization", f"--label={KEY_LABEL}",
                 f"--created={created}")
    key = next(line.split()[1] for line in out.splitlines() if line.startswith("key "))
    secret.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ws.root / ".publet" / "signing.key", secret)
    secret.chmod(0o600)
    KEY_ID.write_text(key + "\n")
    return key


def compose(ws: Workspace, item: Item, cids: dict[str, str], created: str) -> str:
    x = item.input(cids)
    at = f"--created={created}"
    location = x.get("defines", {}).get("location")
    if location and "lat" in location:
        import h3

        x["defines"]["location"] = {"h3": h3.latlng_to_cell(location["lat"], location["lng"],
                                                            location["resolution"])}
    if x["kind"] == "define":
        args = ["compose", at, "--class=definitional", f"--content={x['content']}", "--scope=unconditional",
                f"--defines={ws.file(item.id + '.json', x['defines'])}", *[f"--depends={d}" for d in x["depends"]]]
    elif x["kind"] == "procedure":
        args = ["compose", at, f"--class={x['class']}", f"--content={x['content']}", "--scope=unconditional"]
    elif x["kind"] == "fact":
        args = ["compose", at, "--class=empirical", f"--content={x['content']}", "--scope=unconditional",
                f"--method={x['method']}", *[f"--depends={d}" for d in x["depends"]],
                f"--data={ws.file(item.id + '.data.json', x['data'])}",
                *[f"--statement={s}" for s in x["statements"]]]
        for source in x["sources"]:
            args += [f"--source={source['ref']}", f"--source-locator={source['locator']}"]
    else:
        args = ["annotate", at, "--kind=assessment", f"--target={x['target']}", "--verdict=undetermined",
                f"--grounds={x['note']}", "--scope=unconditional"]
    return ws.run(*args).split()[0]


def withdraw(ws: Workspace, item_id: str, cid: str, created: str, registry_name: str = "The facts registry") -> list[str]:
    """Retract an object: a short claim saying why, and `retracts` from it."""
    why = ws.run("compose", f"--created={created}", "--class=normative", "--scope=unconditional",
                 f"--content={registry_name} no longer states {item_id}.").split()[0]
    rel = ws.run("relate", f"--created={created}", "--kind=retracts", f"--from={why}", f"--to={cid}",
                 "--scope=unconditional").split()[0]
    return [why, rel]


def gather(path: Path = REGISTRY, *, sign: bool = True) -> Plan:
    """Gather the registry into corpus/objects/ by the rules above.

    With sign=False nothing is signed or written: the plan is returned and,
    when nothing has been recorded yet, the record is adopted from the
    objects already committed (each item composed keylessly must match one).
    """
    reg = registry(path)
    gathered = load_gathered()
    start = time.monotonic()
    fetch(gathered)
    root = Path(tempfile.mkdtemp(prefix="facts-"))
    try:
        its = items(reg)
        p = plan(its, gathered)
        ws = Workspace(pub_binary(), root)
        key = use_key(ws, reg["created"], sign=sign)
        ws.hold(OBJECTS)
        recorded = gathered["items"]
        cids = {k: v["cid"] for k, v in recorded.items()}
        first = not recorded
        made: list[str] = []
        steps = progress.Steps("composing items", len(its) - len(p.keep))
        for item in its:
            if item.id in p.keep:
                continue
            steps.tick()
            created = reg["created"] if item.id in p.compose and first else now()
            cid = compose(ws, item, cids, created)
            made.append(cid)
            if item.id in p.revise:
                old = recorded[item.id]["cid"]
                if item.kind == "open":
                    made += withdraw(ws, item.id, old, created)
                else:
                    made.append(ws.run("relate", f"--created={created}", "--kind=supersedes", f"--from={cid}",
                                       f"--to={old}", "--scope=unconditional").split()[0])
            cids[item.id] = cid
            recorded[item.id] = {"cid": cid, "digest": item.digest(cids)}
        for item_id in p.retract:
            made += withdraw(ws, item_id, recorded[item_id]["cid"], now())
            recorded[item_id]["retracted"] = True
        if not sign:
            if first:
                missing = [c for c in made if not (OBJECTS / filename(c)).exists()]
                if missing:
                    raise GatherError(f"cannot adopt: {len(missing)} item(s) do not match a committed object")
                gathered["objects"] = sorted(p.name for p in OBJECTS.glob("*.cbor"))
                gathered["storage"] = addresses(gathered["objects"], OBJECTS)
                GATHERED.write_text(json.dumps({"comment": COMMENT, "key": key, **gathered}, indent=1) + "\n")
            return p
        steps = progress.Steps("signing objects", len(made))
        for cid in made:
            ws.run("sign", f"--purpose={PURPOSE}", f"--target={cid}", f"--created={now()}")
            steps.tick()
        added = export(ws)
        gathered["objects"] = sorted(set(gathered["objects"]) | added
                                     | {p.name for p in OBJECTS.glob("*.cbor")})
        gathered["storage"] = dict(sorted((gathered.get("storage", {})
                                           | addresses(gathered["objects"], OBJECTS)).items()))
        GATHERED.write_text(json.dumps({"comment": COMMENT, "key": key, **gathered}, indent=1) + "\n")
        print(f"kept {len(p.keep)}, composed {len(p.compose)}, revised {len(p.revise)}, "
              f"retracted {len(p.retract)}; {len(added)} object(s) added to {OBJECTS} "
              f"in {progress.elapsed(start)}")
        return p
    finally:
        shutil.rmtree(root, ignore_errors=True)


COMMENT = ("Written by `make gather`; do not edit. For each registry item, the digest of the input it was "
           "composed from and the object it became; every file in corpus/objects/; and each "
           "file's storage address, the SHA-256 of its bytes. "
           "`python -m review_tooling.facts check` compares it with the registry and the files.")


def export(ws: Workspace, objects: Path | None = None) -> set[str]:
    """Add the workspace's new objects to `objects` (corpus/objects/), never removing one."""
    objects = OBJECTS if objects is None else objects
    ws.run("bundle", f"--out={ws.root / 'export'}")
    exported = ws.root / "export" / "pub" / "v1" / "object"
    policy = next(line.split("=", 1)[1] for line in (ws.root / ".publet" / "config").read_text().splitlines()
                  if line.startswith("policy="))
    objects.mkdir(parents=True, exist_ok=True)
    added = set()
    for path in sorted(exported.iterdir()):
        target = objects / filename(path.name)
        if path.name != policy and not target.exists():
            target.write_bytes(path.read_bytes())
            added.add(target.name)
    return added
