# Optional VCR.py for the web tape of a Run Tape

The web tape of a Run Tape (#1364) uses VCR.py, pinned exactly in the
`tape` extra. This is a scoped exception to the zero-runtime-dependency
design in ADRs 0007, 0009 and 0010, as ADR 0020 is for pypdf: the core
installation remains stdlib-only, and only `autoscout/web_tape.py`
imports VCR.py, lazily. Without it a night that asks for web taping runs
untaped with `run_tape_web_library_missing` in the workflow log and the
same result, and a replay of a tape that holds web requests refuses with
the same reason.

VCR.py gives the cassette, its matching of a request by method, URL and
body, the order in which a repeated request gets its recorded answers,
the persister and serializer extension points, and the played-back
response. Writing these by hand would be a second, less tested copy of a
library made for exactly this.

Two parts of VCR.py are not used, because they would change the night:

- Its recording reads a response's whole body before the caller gets it.
  That defeats the size and deadline bounds the fetchers put on a slow or
  endless body (#1289), and adds network time. AutoScout records by
  copying the bytes the caller reads, as it reads them.
- Its patching replaces `http.client`'s classes for the whole process
  and swaps them back for a moment around each real connection. With the
  Kirkus pass on a thread beside capture, that is not safe. AutoScout
  sets only `http.client.HTTPConnection.__new__`, which builds each
  connection from the recording or replaying class for the asking
  thread's stage; `http.client`'s classes keep their identity.

Only `vcrpy` is pinned; its own dependencies (PyYAML, wrapt) follow its
requirements. A machine that tapes the web installs the extra by hand
once (`pip install -e ".[tape]"`); the code gate keeps an installed extra
up to date from then on. The web tape's tests skip without it.
