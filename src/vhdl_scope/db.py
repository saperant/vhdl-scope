"""SQLite schema and helpers for the vhdl-scope index.

The tables are those of slang-scope (the query side is shared code in spirit), with VHDL
words in the kind columns: entity for module, process for always.
"""

from __future__ import annotations

import os
import sqlite3

SCHEMA_VERSION = "v3"
DEFAULT_DB = os.path.join(".vhdl-scope", "index.db")

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);

-- VHDL names are not case sensitive: the name columns compare that way (COLLATE NOCASE)
-- and hold the name as its declaration writes it.

-- Source files that took part in the build.
CREATE TABLE file(id INTEGER PRIMARY KEY, path TEXT UNIQUE, mtime REAL, size INTEGER);

-- Definitions as written in source: module / interface / program / package.
CREATE TABLE def(id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE, kind TEXT,
                 file_id INTEGER, line INTEGER,
                 end_line INTEGER);

-- A body is one unique elaboration of a definition (definition + parameter values).
-- All instances with identical elaboration share one body. Packages and $unit are bodies too.
CREATE TABLE body(id INTEGER PRIMARY KEY, def_name TEXT COLLATE NOCASE, kind TEXT, canon_path TEXT,
                  n_inst INTEGER DEFAULT 0);

-- Symbols declared inside a body. rel is the path relative to the body (through generate
-- blocks). kind: net var param localparam typeparam typedef function task enum ifport.
-- dir is set for ports: in out inout ref. width is in bits. value is set for params / enums.
-- overridden = 1 for a parameter whose value was set by the instantiation.
-- type_id is set when the signal has structure (a vector, an array, a struct): see type.
CREATE TABLE sym(id INTEGER PRIMARY KEY, body_id INTEGER, rel TEXT COLLATE NOCASE,
                 name TEXT COLLATE NOCASE, kind TEXT,
                 dir TEXT, type TEXT, width INTEGER, value TEXT, file_id INTEGER, line INTEGER,
                 overridden INTEGER, type_id INTEGER);

-- Shape of signal types, to turn a select such as sig[2].data[7:4] into the bit range that
-- access / conn_sym rows use (bit 0 = least significant bit of the whole signal), and back.
-- kind p: packed array or vector, index `right` is at bit 0. kind u: unpacked array, index
-- `left` is at bit 0. kind s: struct or union, members in field. elem is the type of one
-- element (NULL: a single bit, or something without structure). width is in bits.
CREATE TABLE type(id INTEGER PRIMARY KEY, kind TEXT, left INTEGER, right INTEGER,
                  elem INTEGER, width INTEGER);
-- Direct members of a struct / union type: bit range inside it and the member's own type.
-- tname is the name of the member's type as declared (the enum type of a state field).
CREATE TABLE field(type_id INTEGER, name TEXT, lo INTEGER, hi INTEGER, ftype INTEGER,
                   tname TEXT);

-- Instances directly inside a body (rel goes through generate blocks). child_body is NULL
-- for a black box (unknown module). bind is set for an instance that a bind directive put
-- there: the target of the directive as written (a module name or an instance path); file
-- and line are then those of the directive.
CREATE TABLE child(id INTEGER PRIMARY KEY, body_id INTEGER, rel TEXT COLLATE NOCASE,
                   name TEXT COLLATE NOCASE, def_name TEXT COLLATE NOCASE,
                   child_body INTEGER, file_id INTEGER, line INTEGER, bind TEXT);

-- Interface port binding of a child, relative to the parent body.
-- kind: local (ref = rel path of interface instance in parent), port (ref = parent's own
-- interface port name), abs (ref = absolute path).
CREATE TABLE child_ifconn(child_id INTEGER, port TEXT, kind TEXT, ref TEXT, modport TEXT);

-- The fully expanded instance tree.
CREATE TABLE inst(id INTEGER PRIMARY KEY, parent INTEGER, path TEXT COLLATE NOCASE UNIQUE,
                  name TEXT COLLATE NOCASE,
                  def_name TEXT COLLATE NOCASE, body_id INTEGER, child_id INTEGER, depth INTEGER);

-- Resolved interface port binding per instance: target is the path of the interface instance.
CREATE TABLE ifconn(inst_id INTEGER, port TEXT, target TEXT, modport TEXT);

-- Processes: always_ff always_comb always_latch always initial final assign gate alias task
-- function, and the module level assertions assert assume cover (their flows write nothing).
-- seq = 1 when edge triggered. clock is the event control text.
CREATE TABLE proc(id INTEGER PRIMARY KEY, body_id INTEGER, kind TEXT, seq INTEGER, clock TEXT,
                  file_id INTEGER, line INTEGER, end_line INTEGER);

-- One flow per assignment (or per connection of a gate primitive, or per assertion: a flow
-- of kind assert / assume / cover reads signals and writes none). ctx_id is the innermost
-- enclosing condition (if / case / loop), NULL when unconditional. value is the right-hand
-- side as written when it reads no signal (a literal, an enum value, a parameter). copy is 1
-- when the assignment moves one object or part of one as it is (`r <= r_next`): bit n of what
-- is written is bit n of what is read, counted from the low end of each access.
CREATE TABLE flow(id INTEGER PRIMARY KEY, proc_id INTEGER, body_id INTEGER, file_id INTEGER,
                  line INTEGER, ctx_id INTEGER, kind TEXT, value TEXT, copy INTEGER);

-- What a flow touches. role: w (written), r (data read), c (control read: an index
-- expression of the target), k (clock / event of the process).
-- Target is either sym_id (same body) or foreign: fkind port (fa = interface port name,
-- fb = member path inside the interface), down (fa = path below this body), abs (fa = path).
-- lo/hi is the bit range; NULL means the whole symbol.
CREATE TABLE access(flow_id INTEGER, role TEXT, sym_id INTEGER, fkind TEXT, fa TEXT, fb TEXT,
                    lo INTEGER, hi INTEGER);

-- Condition contexts form a tree per process. A flow is controlled by the signals of its
-- ctx and of every ancestor ctx; ctrl holds the signals each level adds (same target
-- encoding as access). kind / text say which branch a level is: if (text = the condition,
-- holds the flows of the true branch), else (child of an if), case (text = the selector),
-- item (child of a case, text = the item expressions), default, loop. Only if / case /
-- loop levels have ctrl rows.
CREATE TABLE ctx(id INTEGER PRIMARY KEY, parent INTEGER, proc_id INTEGER, body_id INTEGER,
                 kind TEXT, text TEXT);
CREATE TABLE ctrl(ctx_id INTEGER, sym_id INTEGER, fkind TEXT, fa TEXT, fb TEXT,
                  lo INTEGER, hi INTEGER);

-- Port connections of a child instance, in the parent body. dir: in out inout ref.
CREATE TABLE conn(id INTEGER PRIMARY KEY, child_id INTEGER, body_id INTEGER, port TEXT,
                  dir TEXT, expr TEXT, file_id INTEGER, line INTEGER);
-- conn_sym: the signals in the connection expression. off is the bit of the port that bit
-- lo of the signal connects to; NULL when the expression does not map bit for bit (anything
-- but a select or a concatenation of selects), in which case a trace has to assume that
-- every bit of the port depends on every bit of the signal.
CREATE TABLE conn_sym(conn_id INTEGER, sym_id INTEGER, fkind TEXT, fa TEXT, fb TEXT,
                      lo INTEGER, hi INTEGER, off INTEGER);

-- Every source occurrence of a symbol. role: r w c k p (port connection) t (a type used in
-- a declaration) x (other). For a parameter, w is an override at an instantiation.
CREATE TABLE ref(sym_id INTEGER, file_id INTEGER, line INTEGER, col INTEGER, role TEXT);

-- Generate constructs of a body, the branches that are off included. kind: if else case
-- default loop. cond is the condition that selects the block, written with the body's
-- parameters (else branches are negated: !(A)). count is 1 for a live block, 0 for one that
-- is off, the number of iterations for a loop. contents lists what a block that is off
-- would instantiate, as 'name:module' words.
CREATE TABLE gen(body_id INTEGER, rel TEXT COLLATE NOCASE, kind TEXT, cond TEXT, count INTEGER,
                 file_id INTEGER, line INTEGER, end_line INTEGER, contents TEXT);

-- Regions between `ifdef / `ifndef / `elsif / `else / `endif, from a lexical scan. cond is
-- what must hold for the region to be compiled: FOO, !FOO, !FOO && BAR. Nested regions each
-- carry their own condition only.
CREATE TABLE ifdef(file_id INTEGER, line INTEGER, end_line INTEGER, cond TEXT);

CREATE TABLE macro(name TEXT, file_id INTEGER, line INTEGER, params TEXT, body TEXT);
CREATE TABLE macro_use(name TEXT, file_id INTEGER, line INTEGER);
CREATE TABLE include(file_id INTEGER, line INTEGER, target TEXT);

CREATE TABLE diag(severity TEXT, code TEXT, message TEXT, file_id INTEGER, line INTEGER,
                  col INTEGER);
"""

INDEXES = """
CREATE INDEX def_name ON def(name);
CREATE INDEX body_def ON body(def_name);
CREATE INDEX sym_body ON sym(body_id, rel);
CREATE INDEX sym_name ON sym(name);
CREATE INDEX field_type ON field(type_id);
CREATE INDEX child_body ON child(body_id);
CREATE INDEX child_def ON child(def_name);
CREATE INDEX child_ifconn_child ON child_ifconn(child_id);
CREATE INDEX inst_parent ON inst(parent);
CREATE INDEX inst_body ON inst(body_id);
CREATE INDEX inst_def ON inst(def_name);
CREATE INDEX ifconn_inst ON ifconn(inst_id);
CREATE INDEX ifconn_target ON ifconn(target);
CREATE INDEX proc_body ON proc(body_id);
CREATE INDEX flow_proc ON flow(proc_id);
CREATE INDEX flow_ctx ON flow(ctx_id);
CREATE INDEX ctx_parent ON ctx(parent);
CREATE INDEX ctrl_ctx ON ctrl(ctx_id);
CREATE INDEX ctrl_sym ON ctrl(sym_id);
CREATE INDEX ctrl_foreign ON ctrl(fkind, fa, fb);
CREATE INDEX access_flow ON access(flow_id);
CREATE INDEX access_sym ON access(sym_id, role);
CREATE INDEX access_foreign ON access(fkind, fa, fb);
CREATE INDEX conn_child ON conn(child_id);
CREATE INDEX conn_sym_conn ON conn_sym(conn_id);
CREATE INDEX conn_sym_sym ON conn_sym(sym_id);
CREATE INDEX conn_sym_foreign ON conn_sym(fkind, fa, fb);
CREATE INDEX ref_sym ON ref(sym_id);
CREATE INDEX gen_body ON gen(body_id);
CREATE INDEX ifdef_file ON ifdef(file_id);
CREATE INDEX macro_name ON macro(name);
CREATE INDEX macro_use_name ON macro_use(name);
CREATE INDEX include_target ON include(target);
"""


class IndexError_(Exception):
    """A problem with the index that the user can act on."""


def create(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = sqlite3.connect(tmp)
    con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;")
    con.executescript(SCHEMA)
    return con


def finish(con: sqlite3.Connection, path: str) -> None:
    con.executescript(INDEXES)
    con.execute("ANALYZE")
    con.commit()
    con.close()
    os.replace(path + ".tmp", path)


def find_db(path: str | None) -> str:
    """Locate the index: explicit path, $VHDL_SCOPE_DB, or search upwards from cwd."""
    if path:
        return path
    env = os.environ.get("VHDL_SCOPE_DB")
    if env:
        return env
    d = os.getcwd()
    while True:
        cand = os.path.join(d, DEFAULT_DB)
        if os.path.exists(cand):
            return cand
        parent = os.path.dirname(d)
        if parent == d:
            return DEFAULT_DB
        d = parent


def open_ro(path: str | None) -> sqlite3.Connection:
    path = find_db(path)
    if not os.path.exists(path):
        raise IndexError_(f"no index at {path}: run `vhdl-scope build --top ENTITY FILES...` first")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    ver = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    if ver is None or ver[0] != SCHEMA_VERSION:
        raise IndexError_(f"index {path} was built by another version: rebuild it")
    return con


def stale_files(con: sqlite3.Connection, limit: int = 3) -> list[str]:
    """Source files and command files that changed (or vanished) after the build."""
    import json

    out = []
    rows = list(con.execute("SELECT path, mtime, size FROM file"))
    extra = con.execute("SELECT value FROM meta WHERE key='inputs'").fetchone()
    if extra and extra[0]:
        rows += [tuple(r) for r in json.loads(extra[0])]
    for path, mtime, size in rows:
        if mtime is None:
            continue  # not a file at build time either (a buffer the frontend made)
        try:
            st = os.stat(path)
        except OSError:
            out.append(path)
        else:
            if st.st_mtime != mtime or st.st_size != size:
                out.append(path)
        if len(out) >= limit:
            break
    return out


def build_recipe(path: str) -> tuple[list[str], str]:
    """(build arguments, working directory) an index was built with. Works on
    an index of any schema version: rebuilding is how one gets a current one."""
    import shlex

    if not os.path.exists(path):
        raise IndexError_(f"no index at {path}: run `vhdl-scope build --top ENTITY FILES...` first")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        meta = dict(con.execute("SELECT key, value FROM meta"))
    except sqlite3.Error as ex:
        raise IndexError_(f"{path} is not a vhdl-scope index: {ex}") from ex
    finally:
        con.close()
    if not meta.get("args") or not meta.get("cwd"):
        raise IndexError_(f"index {path} does not record how it was built: run "
                          "`vhdl-scope build --top ENTITY FILES...`")
    return shlex.split(meta["args"]), meta["cwd"]


def is_stale(path: str) -> bool:
    """Whether an index is older than its sources, or was written by another version."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ver = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        return ver is None or ver[0] != SCHEMA_VERSION or bool(stale_files(con, 1))
    except sqlite3.Error:
        return True
    finally:
        con.close()
