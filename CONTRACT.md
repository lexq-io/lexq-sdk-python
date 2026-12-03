# Client contract

The Python client follows v0.2.0 of the LexQ SDK specification. The specification's
version numbers are separate from the client's. [spec/SPEC.md](spec/SPEC.md) is an
unchanged copy of that version and says what the client must do when it calls LexQ. This
file lists where the client does not yet do what that version says, and it maps the
specification onto Python.

## Not followed yet

The client falls short of that version in six places:

- **Cancellation** ([Cancellation](spec/SPEC.md#cancellation)): a call cannot be
  canceled. The client has only blocking calls, and `execute` takes no argument that
  cancels one.
- **Where the client starts**
  ([Sending a request](spec/SPEC.md#sending-a-request)): the client tells where it runs
  by `sys.platform` alone.
  - Python 3.11 and 3.12 report `linux` on Android, so the client starts in an Android
    app built with them. It also starts in an iOS, tvOS, visionOS, or watchOS app built
    with them, unless that app's Python reports `ios`, `tvos`, `visionos`, or `watchos`.
  - Where `sys.platform` is `emscripten`, the client cannot tell a web page from a
    server, so it also refuses to start on a server that runs an Emscripten build of
    Python.
- **Numbers too long to write** ([LexQ limits](spec/SPEC.md#lexq-limits)): an `int`
  with more digits than `sys.get_int_max_str_digits()` allows, 4,300 by default, fails
  the call as `invalid_input` instead of going to LexQ, because `str()` refuses to write
  it. Writing an `int` of a million digits through `Decimal` instead took about 20
  seconds on Python 3.11 and 3.13, and LexQ answers a number with more than 34 digits
  before the decimal point with `400` (`P-064`). A `Decimal` whose adjusted exponent has
  more digits than `sys.get_int_max_str_digits()` allows, which only the pure-Python
  implementation of `decimal` can make, also fails the call as `invalid_input`.
- **Deep responses** ([Reading a response](spec/SPEC.md#reading-a-response)): `json.loads`
  reads nesting by recursion, so reading a response nested 512 levels deep, the most the
  client reads, can use up a small thread stack or the recursion limit.
  - On macOS, Python 3.13 crashed reading a body of objects nested 512 levels deep in a
    thread with a 64 KiB stack, and read it in one with 80 KiB.
  - On macOS, Python 3.11 read it with a 64 KiB stack but counts each level toward the
    recursion limit. Under the default limit of 1,000, a call made from code 480 frames deep
    got the decision, and one made from code 485 frames deep failed as `response`.
- **Many `100` answers in a row**
  ([Reading a response](spec/SPEC.md#reading-a-response)): the client leaves each `100` to
  `http.client`, which in some versions, such as Python 3.11.18, takes at most 99 of them in
  a row. An attempt that gets 100 or more in a row fails as `connection` there. Python
  3.13.12, which predates that limit, read the decision after 1,000 of them.
- **A body near the limit with more than 1 MiB of headers or chunk framing**
  ([Reading a response](spec/SPEC.md#reading-a-response)): the client stops reading a
  connection once it has read 1 MiB more than the largest body it reads. The status lines
  and headers of the answer and of any interim answers before it, and the framing of a
  chunked body, count toward that 1 MiB. A 16 MiB body after about 900,000 bytes of headers
  was read, and one after about 1,200,000 bytes failed as larger than the limit. A body of
  16,515,072 bytes failed the same way in 64-byte chunks, and was read in 8,192-byte chunks.

## Language mapping

| What the specification leaves to each SDK | The Python client |
|---|---|
| The shape of a call | `execute` is a blocking call. It returns a `DecisionResult` that holds LexQ's decision, or a `FallbackResult` that holds the fallback's value with the error. If the fallback raises, `execute` raises that exception. `fallback` is a required keyword-only argument: a call without one raises `TypeError` before anything is sent, and mypy and pyright report the call as an error. A test runs both checkers on such a call and fails if either accepts it. |
| The error type, and how a programming error is reported | The fallback receives a `LexqError`, a subclass of `Exception`. A programming error makes the constructor or the call raise before anything is sent: `TypeError` for an argument of the wrong type, and `ValueError` for one out of range, such as a deadline of 0 or less, or of more than a day, or a group ID that the specification or this file rules out. A `bool` never counts as a number. Where the client refuses to start, the constructor raises `RuntimeError`. |
| How it writes the reasons and the two values of `source` | As strings. `error.reason` is `"breaker_open"`, `"invalid_input"`, `"deadline"`, `"timeout"`, `"connection"`, or `"response"`, and `result.source` is `"lexq"` or `"fallback"`. The type hints declare each as a `Literal` of those strings. When a version of the specification adds a reason, the client adds it to that `Literal`, and [CONTRIBUTING.md](CONTRIBUTING.md) counts that as a breaking change. |
| The exact decimal type, and how to compare two numbers by value | `decimal.Decimal`, which keeps the digits and the exponent, so `1.50` stays `Decimal('1.50')`. Compare two numbers with `==`, which compares by value: `Decimal('20') == Decimal('20.0')` is `True`. Arithmetic rounds to the precision of the current decimal context, 28 significant digits by default, so `Decimal('1' * 40) + 0` keeps 28 of the 40 digits. `totalProcessingTimeMs` is an `int`. |
| The text it writes for a number that carries no text of its own | A `float` goes out as `repr()` writes it, so `0.1` goes out as `0.1`, `150000.0` as `150000.0`, `0.0000001` as `1e-07`, `1e21` as `1e+21`, and `-0.0` as `-0.0`. An `int` goes out as its decimal digits. A `Decimal` goes out as the C implementation's `str()` writes it in a decimal context whose `capitals` is `1`, regardless of the current decimal context, so `Decimal('1.50')` goes out as `1.50`, `Decimal('0.0000001')` as `1E-7`, and `Decimal('1E+400')` keeps its exponent. |
| The cancellation mechanism | None yet. See [Not followed yet](#not-followed-yet). |
| Where it refuses to start | The constructor raises `RuntimeError` where `sys.platform` is `emscripten`, as in Pyodide, which runs Python in a web page, and where it is `ios`, `tvos`, `visionos`, `watchos`, or `android`, as in an app built for those platforms with Python 3.13 or later. A desktop app looks like a server to the client, so the client starts there, and the documentation says to keep the client out of desktop apps. |
| How a field LexQ adds later reaches the caller | The decision keeps every field of `data` in `result.data`, a read-only mapping in which each nested JSON object is a dict and each JSON list a list, so a field LexQ adds, even one inside a trace, reaches the caller before the client names it. The fields the specification names are also attributes in snake case, such as `result.trace_id`. When a later release names a field that LexQ added, its attribute is `None` where the field is missing or `null`. A field that holds a LexQ enum value, such as `status` in `decisionTraces`, is a `str` or `None`, so `null` and a value LexQ adds later both arrive. |
| Which collections it refuses because it cannot rely on their order | Every `set` and `frozenset`. Python randomizes the hash of a string in each process, so a set of strings can iterate in a different order each time the process starts. The client sends only a `list` or a `tuple` as a JSON list, so it also refuses any other iterable that is not a `str` or a mapping, even a dict view, which follows its dict's order. A mapping goes out as a JSON object, whose key order LexQ ignores. |
| Which key names could change how its own objects behave or which types its parser creates, and how it keeps them ordinary keys | None. The client's JSON reader creates only dicts, lists, strings, `Decimal` values, booleans, and `None`, and the client's attributes are the fixed ones its code defines, never ones named after a key it receives, so a key such as `__class__` stays an ordinary key. |
| How one client is shared across concurrent calls | A service creates one client and shares it. The client is safe to call from many threads at once, and those calls share its breaker. |
| Any rule that only its language has | `True` and `False` go out as `true` and `false`, though `bool` is a subclass of `int`. A key in the facts or contexts that is not a `str` fails the call as `invalid_input`, because `json.dumps` writes the key `1` as `"1"`. So does a `float` or `Decimal` that is NaN or infinite, because JSON has no such number: `json.dumps` writes the float NaN as `NaN`. The facts and contexts may hold only a mapping with `str` keys, a `list`, a `tuple`, a `str`, a `bool`, `None`, an `int`, a `float`, and a `Decimal`. Any other value, such as `bytes`, a `datetime`, or an `Enum` member that is not also one of these types, fails the call as `invalid_input`, and so does a list or mapping that contains itself, or a mapping that gives the same key twice. An exception that the facts or contexts raise while the client reads them, such as one from a dict that another thread changes, also fails the call as `invalid_input`, and the error names at most the exception's class, never its message, because the message can hold a value. Apart from `bool`, a subclass of `str`, `int`, `float`, or `Decimal` goes out as a value of that type, so an `IntEnum` member goes out as its number. A `str` can hold a high surrogate followed by a low one as two separate code points. Such a pair in the facts or contexts fails the call as `invalid_input`, because LexQ reads their two escapes as one character. A group ID that holds such a pair is a programming error, as one that holds an unpaired surrogate is: UTF-8 cannot carry a surrogate code point, so `execute` raises `ValueError` before sending anything. In a response, every number other than `totalProcessingTimeMs` is read as a `Decimal`, so an integer of more than 4,300 digits, which makes `json.loads` fail by default, is read in full. A number whose exponent as a `Decimal` is below `decimal.MIN_ETINY` or whose adjusted exponent is above `decimal.MAX_EMAX`, such as `1e1000000000000000000`, fails the call as `response`, even when the current decimal context does not trap `InvalidOperation`. `NaN` or `Infinity` makes the body not JSON, though `json.loads` accepts both by default. The client counts the nesting of a response body before `json.loads` reads it, because `json.loads` reads nesting by recursion and can crash the process instead of raising `RecursionError`: in a thread with a 1 MiB stack on macOS, Python 3.13 crashed on a body nested 8,000 levels deep. The client sends with `http.client`, never `urllib.request`, which follows a `302` to a `POST` with a `GET` that carries `x-api-key` again. `http.client` skips a `100` before the final answer but returns any other `1xx` as if it were final, so the client reads past each of `102` to `199` itself. The timeout of `http.client` covers one read at a time: with a one-second timeout, a body that arrived one byte every 0.1 seconds took about 3 seconds and did not time out. So the client cuts each read to the time the attempt has left. Some versions of `http.client` read a chunk whose size line says `-1` until the connection closes, so the client also counts every byte it reads from the connection, as [Not followed yet](#not-followed-yet) describes. `socket.create_connection` resolves the host name before it applies any timeout, so the client resolves it in a worker thread, with at most 16 lookups at once in each Python interpreter, and stops waiting when the attempt's time runs out. A `KeyboardInterrupt` or `SystemExit` raised during a call passes through without the fallback, leaves the breaker's count alone, and frees the breaker's trial for a later call. In a key path in an error message, the client also escapes each code point that the running Python's Unicode database leaves unassigned (`Cn`), because a later Unicode version can make it a format character, and in LexQ's message it makes each run of them one space. Each such escape or space counts toward the length at which the text is cut. The text that `repr()` gives a result holds only its trace ID or its error's reason, so a result written to a log carries no fact. A Python 3.15 or later built without the libmpdec library has only the pure-Python implementation of `decimal`. With it, the client writes each `Decimal` and reads each number with its own code, so that a value goes out as the same bytes, and a JSON response body is read as the same values, as with the C implementation. The two implementations can still make different values from the same arguments. For example, from the tuple `(0, (True,), 0)` the C implementation makes `1`, and the pure-Python one stores the letters of `True`, which fails the call as `invalid_input`. The tests of how the client writes and reads JSON also run with the pure-Python implementation. |
