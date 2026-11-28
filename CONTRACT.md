# Client contract

The Python client follows v0.1.0 of the LexQ SDK specification. The specification's
version numbers are separate from the client's. [spec/SPEC.md](spec/SPEC.md) is an
unchanged copy of that version and says what the client must do when it calls LexQ. This
file lists where the client does not yet do what that version says, and it maps the
specification onto Python.

## Not followed yet

The client cannot call LexQ yet, so it does none of what the specification says.
[Language mapping](#language-mapping) says how it will follow the specification. Once it
can, it will still fall short in three places:

- **Cancellation** ([Cancellation](spec/SPEC.md#cancellation)): a call cannot be
  canceled. The client has only blocking calls, and `execute` takes no argument that
  cancels one.
- **Where the client starts**
  ([Sending a request](spec/SPEC.md#sending-a-request)): the client tells where it runs
  by `sys.platform` alone.
  - Python 3.11 and 3.12 report `linux` on Android, so the client starts in an Android
    app built with them. It also starts in an iOS app built with them, unless that
    app's Python reports `ios`.
  - Where `sys.platform` is `emscripten`, the client cannot tell a web page from a
    server, so it also refuses to start on a server that runs an Emscripten build of
    Python.
- **Integers too long to write** ([LexQ limits](spec/SPEC.md#lexq-limits)): an `int`
  with more digits than `sys.get_int_max_str_digits()` allows, 4,300 by default, fails
  the call as `invalid_input` instead of going to LexQ, because `str()` refuses to write
  it. Writing an `int` of a million digits through `Decimal` instead took about 15
  seconds on Python 3.11 and 3.13, and LexQ answers a number with more than 34 digits
  before the decimal point with `400` (`P-064`).

## Language mapping

| What the specification leaves to each SDK | The Python client |
|---|---|
| The shape of a call | `execute` is a blocking call. It returns a result that holds either LexQ's decision or the fallback's value with the error. If the fallback raises, `execute` raises that exception. `fallback` is a required keyword-only argument: a call without one raises `TypeError` before anything is sent, and mypy and pyright report the call as an error. A test runs both checkers on such a call and fails if either accepts it. |
| The error type, and how a programming error is reported | The fallback receives a `LexqError`, a subclass of `Exception`. A programming error makes the constructor or the call raise before anything is sent: `TypeError` for an argument of the wrong type, and `ValueError` for one out of range, such as a deadline that is not positive or not finite, or a group ID that the specification or this file rules out. A `bool` never counts as a number. Where the client refuses to start, the constructor raises `RuntimeError`. |
| How it writes the reasons and the two values of `source` | As strings. `error.reason` is `"breaker_open"`, `"invalid_input"`, `"deadline"`, `"timeout"`, `"connection"`, or `"response"`, and `result.source` is `"lexq"` or `"fallback"`. The type hints declare each as a `Literal` of those strings. When a version of the specification adds a reason, the client adds it to that `Literal`, and [CONTRIBUTING.md](CONTRIBUTING.md) counts that as a breaking change. |
| The exact decimal type, and how to compare two numbers by value | `decimal.Decimal`, which keeps the digits and the exponent, so `1.50` stays `Decimal('1.50')`. Compare two numbers with `==`, which compares by value: `Decimal('20') == Decimal('20.0')` is `True`. Arithmetic rounds to the precision of the current decimal context, 28 significant digits by default, so `Decimal('1' * 40) + 0` keeps 28 of the 40 digits. `totalProcessingTimeMs` is an `int`. |
| The text it writes for a number that carries no text of its own | A `float` goes out as `repr()` writes it, so `0.1` goes out as `0.1`, `150000.0` as `150000.0`, `0.0000001` as `1e-07`, `1e21` as `1e+21`, and `-0.0` as `-0.0`. An `int` goes out as its decimal digits. A `Decimal` goes out as `str()` writes it, so `Decimal('1.50')` goes out as `1.50`, `Decimal('0.0000001')` as `1E-7`, and `Decimal('1E+400')` keeps its exponent. |
| The cancellation mechanism | None yet. See [Not followed yet](#not-followed-yet). |
| Where it refuses to start | The constructor raises `RuntimeError` where `sys.platform` is `emscripten`, as in Pyodide, which runs Python in a web page, and where it is `ios` or `android`, as in an app built for those platforms with Python 3.13 or later. A desktop app looks like a server to the client, so the client starts there, and the documentation says to keep the client out of desktop apps. |
| How a field LexQ adds later reaches the caller | The decision keeps every field of `data` in `result.data`, a read-only mapping in which each nested JSON object is a dict and each JSON list a list, so a field LexQ adds, even one inside a trace, reaches the caller before the client names it. The fields the specification names are also attributes in snake case, such as `result.trace_id`. When a later release names a field that LexQ added, its attribute is `None` where the field is missing or `null`. A field that holds a LexQ enum value, such as `status` in `decisionTraces`, is a `str` or `None`, so `null` and a value LexQ adds later both arrive. |
| Which collections it refuses because it cannot rely on their order | Every `set` and `frozenset`. Python randomizes the hash of a string in each process, so a set of strings can iterate in a different order each time the process starts. The client sends only a `list` or a `tuple` as a JSON list, so it also refuses any other iterable that is not a `str` or a mapping, even a dict view, which follows its dict's order. A mapping goes out as a JSON object, whose key order LexQ ignores. |
| Which key names could change how its own objects behave or which types its parser creates, and how it keeps them ordinary keys | None. The client's JSON reader creates only dicts, lists, strings, `Decimal` values, booleans, and `None`, and the client's attributes are the fixed ones its code defines, never ones named after a key it receives, so a key such as `__class__` stays an ordinary key. |
| How one client is shared across concurrent calls | A service creates one client and shares it. The client is safe to call from many threads at once, and those calls share its breaker. |
| Any rule that only its language has | `True` and `False` go out as `true` and `false`, though `bool` is a subclass of `int`. A key in the facts or contexts that is not a `str` fails the call as `invalid_input`, because `json.dumps` writes the key `1` as `"1"`. So does a `float` or `Decimal` that is NaN or infinite, because JSON has no such number: `json.dumps` writes the float NaN as `NaN`. In a response, every number other than `totalProcessingTimeMs` is read as a `Decimal`, so an integer of more than 4,300 digits, which makes `json.loads` fail by default, is read in full. `NaN` or `Infinity` makes the body not JSON, though `json.loads` accepts both by default. A body nested too deep for `json.loads` is a failure that keeps its status: Python 3.11 raised `RecursionError` on a body nested 1,000 levels deep, and 3.13 on one nested 10,000 levels deep. The client sends with `http.client`, never `urllib.request`, which follows a `302` to a `POST` with a `GET` that carries `x-api-key` again. The timeout of `http.client` covers one read at a time: with a one-second timeout, a body that arrived one byte every 0.1 seconds took about 3 seconds and did not time out. So the client cuts each read to the time the attempt has left. `socket.create_connection` resolves the host name before it applies any timeout, so the client resolves it in a worker thread and stops waiting when the attempt's time runs out. A `KeyboardInterrupt` or `SystemExit` raised during a call passes through without the fallback, leaves the breaker's count alone, and frees the breaker's trial for a later call. A group ID that holds an unpaired surrogate is a programming error, because a URL cannot carry it: `urllib.parse.quote` raises `UnicodeEncodeError` on it. |
