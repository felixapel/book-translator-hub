//! Reference cookie readers. Header text is latin-1 (one char per byte), as
//! Gunicorn/Werkzeug present it to the frozen Python reference.
//!
//! * [`simple_cookie`] is Python 3.11 `http.cookies.SimpleCookie.load`, used
//!   by `cwa_session` cookie selection.
//! * [`reader_cookie_header`] is `reader_session._parse_cookie_header`.
//! * [`cwa_cookie_user`] decodes an (unverified) Flask session or
//!   remember-me payload exactly as `reader_session._cwa_cookie_user`.
use crate::persistence::python_strip;

const CONTROL: fn(char) -> bool = |c| (c as u32) < 32 || c as u32 == 127;

fn ascii_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c')
}
fn word(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_'
}
/// `_LegalKeyChars` under `re.ASCII`.
fn key_char(c: char) -> bool {
    word(c) || "!#%&'~`><@,:/$*+-.^|)(?}{=".contains(c)
}
fn value_char(c: char) -> bool {
    key_char(c) || c == '[' || c == ']'
}
/// `http.cookies._LegalChars`, the `Morsel.set` key check.
fn legal_key(key: &str) -> bool {
    !key.is_empty()
        && key
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "!#$%&'*+-.^_`|~:".contains(c))
}
const RESERVED: [&str; 9] = [
    "expires", "path", "comment", "domain", "max-age", "secure", "httponly", "version", "samesite",
];

/// `\s*(\s+|;|$)` anchored at `p`; the match end, if any.
fn ending(s: &[char], p: usize) -> Option<usize> {
    let mut q = p;
    while q < s.len() && ascii_space(s[q]) {
        q += 1;
    }
    if q < s.len() && s[q] == ';' {
        Some(q + 1)
    } else if q == s.len() || q > p {
        Some(q)
    } else {
        None
    }
}

/// Candidate ends of the `"(?:[^\\"]|\\.)*"` alternative at `p` (at most one).
fn quoted_end(s: &[char], p: usize) -> Option<usize> {
    if s.get(p) != Some(&'"') {
        return None;
    }
    let mut i = p + 1;
    while i < s.len() {
        match s[i] {
            '"' => return Some(i + 1),
            // `.` excludes only a newline; control characters never get here.
            '\\' if i + 1 < s.len() && s[i + 1] != '\n' => i += 2,
            '\\' => return None,
            _ => i += 1,
        }
    }
    None
}

/// Ends of `\w{3},\s[\w\d\s-]{9,11}\s[\d:]{8}\sGMT` at `p`, in greedy order.
fn expires_ends(s: &[char], p: usize) -> Vec<usize> {
    let at = |i: usize, f: &dyn Fn(char) -> bool| s.get(i).is_some_and(|&c| f(c));
    if !(at(p, &word)
        && at(p + 1, &word)
        && at(p + 2, &word)
        && at(p + 3, &|c| c == ',')
        && at(p + 4, &ascii_space))
    {
        return Vec::new();
    }
    let middle = |c: char| word(c) || ascii_space(c) || c == '-';
    let mut run = 0;
    while run < 11 && at(p + 5 + run, &middle) {
        run += 1;
    }
    let mut ends = Vec::new();
    for len in (9..=run).rev() {
        let mut i = p + 5 + len;
        if !at(i, &ascii_space) {
            continue;
        }
        i += 1;
        if !(0..8).all(|k| at(i + k, &|c| c.is_ascii_digit() || c == ':')) {
            continue;
        }
        i += 8;
        if at(i, &ascii_space) && s.get(i + 1..i + 4).is_some_and(|t| t == ['G', 'M', 'T']) {
            ends.push(i + 4);
        }
    }
    ends
}

/// One `_CookiePattern.match(str, i)`: (key, value, end).
fn pattern_match(s: &[char], start: usize) -> Option<(String, Option<String>, usize)> {
    let mut ks = start;
    while ks < s.len() && ascii_space(s[ks]) {
        ks += 1;
    }
    let text = |a: usize, b: usize| s[a..b].iter().collect::<String>();
    let mut ke = ks;
    loop {
        // Lazy key: one more legal key character per attempt.
        if ke >= s.len() || !key_char(s[ke]) {
            return None;
        }
        ke += 1;
        // Optional `\s*=\s*(?P<val>...)` group, tried first (greedy `?`).
        let mut s1 = ke;
        while s1 < s.len() && ascii_space(s[s1]) {
            s1 += 1;
        }
        if s.get(s1) == Some(&'=') {
            let mut max_s2 = s1 + 1;
            while max_s2 < s.len() && ascii_space(s[max_s2]) {
                max_s2 += 1;
            }
            for s2 in (s1 + 1..=max_s2).rev() {
                if let Some(e) = quoted_end(s, s2)
                    && let Some(end) = ending(s, e)
                {
                    return Some((text(ks, ke), Some(text(s2, e)), end));
                }
                for e in expires_ends(s, s2) {
                    if let Some(end) = ending(s, e) {
                        return Some((text(ks, ke), Some(text(s2, e)), end));
                    }
                }
                let mut run = s2;
                while run < s.len() && value_char(s[run]) {
                    run += 1;
                }
                for e in (s2..=run).rev() {
                    if let Some(end) = ending(s, e) {
                        return Some((text(ks, ke), Some(text(s2, e)), end));
                    }
                }
            }
        }
        if let Some(end) = ending(s, ke) {
            return Some((text(ks, ke), None, end));
        }
    }
}

/// `_unquote`, reporting only whether the decoded text has a control character.
fn unquoted_has_control(value: &str) -> bool {
    let chars: Vec<char> = value.chars().collect();
    if chars.len() < 2 || chars[0] != '"' || chars[chars.len() - 1] != '"' {
        return value.chars().any(CONTROL);
    }
    let inner = &chars[1..chars.len() - 1];
    let mut i = 0;
    while i < inner.len() {
        if inner[i] == '\\' && i + 1 < inner.len() {
            let octal = inner.get(i + 1..i + 4).filter(|t| {
                ('0'..='3').contains(&t[0])
                    && ('0'..='7').contains(&t[1])
                    && ('0'..='7').contains(&t[2])
            });
            if let Some(t) = octal {
                let code = t.iter().fold(0, |n, d| n * 8 + d.to_digit(8).unwrap());
                if code < 32 || code == 127 {
                    return true;
                }
                i += 4;
            } else {
                if CONTROL(inner[i + 1]) {
                    return true;
                }
                i += 2;
            }
        } else {
            if CONTROL(inner[i]) {
                return true;
            }
            i += 1;
        }
    }
    false
}

/// `SimpleCookie().load(raw)`: insertion-ordered `(name, coded_value)`.
/// `Err` is a raised `CookieError`; an invalid string loads nothing.
/// A cookie header the reference parser rejects.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CookieRejected;

pub fn simple_cookie(raw: &str) -> Result<Vec<(String, String)>, CookieRejected> {
    enum Item {
        /// Name, value, and whether the value was `_unquote`d (reserved
        /// names) or kept raw (`$`-prefixed attributes).
        Attribute(String, Option<String>, bool),
        KeyValue(String, String),
    }
    let s: Vec<char> = raw.chars().collect();
    let mut items = Vec::new();
    let mut morsel_seen = false;
    let mut i = 0;
    while i < s.len() {
        let Some((key, value, end)) = pattern_match(&s, i) else {
            break;
        };
        i = end;
        let lower = key.to_ascii_lowercase();
        if let Some(stripped) = key.strip_prefix('$') {
            if morsel_seen {
                items.push(Item::Attribute(stripped.to_owned(), value, false));
            }
        } else if RESERVED.contains(&lower.as_str()) {
            if !morsel_seen {
                return Ok(Vec::new());
            }
            match value {
                None if matches!(lower.as_str(), "secure" | "httponly") => {
                    items.push(Item::Attribute(key, None, true))
                }
                None => return Ok(Vec::new()),
                Some(value) => items.push(Item::Attribute(key, Some(value), true)),
            }
        } else if let Some(value) = value {
            items.push(Item::KeyValue(key, value));
            morsel_seen = true;
        } else {
            return Ok(Vec::new());
        }
    }
    let mut cookies: Vec<(String, String)> = Vec::new();
    for item in items {
        match item {
            Item::Attribute(key, value, unquoted) => {
                // Morsel.__setitem__: reserved attribute, no control character.
                let control = value.as_deref().is_some_and(|v| {
                    if unquoted {
                        unquoted_has_control(v)
                    } else {
                        v.chars().any(CONTROL)
                    }
                });
                if !RESERVED.contains(&key.to_ascii_lowercase().as_str()) || control {
                    return Err(CookieRejected);
                }
            }
            Item::KeyValue(key, coded) => {
                if RESERVED.contains(&key.to_ascii_lowercase().as_str())
                    || !legal_key(&key)
                    || unquoted_has_control(&coded)
                {
                    return Err(CookieRejected);
                }
                match cookies.iter_mut().find(|(name, _)| *name == key) {
                    Some(existing) => existing.1 = coded,
                    None => cookies.push((key, coded)),
                }
            }
        }
    }
    Ok(cookies)
}

/// `auth._selected_cookies` selection over [`simple_cookie`]: the
/// header pre-check (non-empty, at most 8192 chars, no control
/// character), then the configured names in order, keeping only
/// pairs whose coded value is non-empty. `Err` rejects exactly as
/// the reference raises `AuthRejected` (including no selected pair).
pub fn selected_simple_cookies(
    raw: &str,
    names: &[&str],
) -> Result<Vec<(String, String)>, CookieRejected> {
    if raw.is_empty() || raw.chars().count() > 8192 || raw.chars().any(CONTROL) {
        return Err(CookieRejected);
    }
    let parsed = simple_cookie(raw)?;
    let selected: Vec<(String, String)> = names
        .iter()
        .filter_map(|name| {
            parsed
                .iter()
                .find(|(key, value)| key == name && !value.is_empty())
                .cloned()
        })
        .collect();
    if selected.is_empty() {
        Err(CookieRejected)
    } else {
        Ok(selected)
    }
}

/// The ordered `"; "`-joined header for `names` present in `cookies`,
/// in `names` order (the `reader_session._credentials` CWA and Kavita
/// ordered lists). `None` when no name is present.
pub fn ordered_cookie_header(cookies: &[(String, String)], names: &[&str]) -> Option<String> {
    let parts: Vec<String> = names
        .iter()
        .filter_map(|name| {
            cookies
                .iter()
                .find(|(key, _)| key == name)
                .map(|(_, value)| format!("{name}={value}"))
        })
        .collect();
    if parts.is_empty() {
        None
    } else {
        Some(parts.join("; "))
    }
}

/// The `("; ".join, "\0".join)` rendering of selected pairs
/// (`auth._selected_cookies`): the upstream Cookie header and the
/// canonical tenant material split back apart at verification time.
pub fn selected_cookie_pair(selected: &[(String, String)]) -> (String, String) {
    let render = |separator: &str| {
        selected
            .iter()
            .map(|(name, value)| format!("{name}={value}"))
            .collect::<Vec<_>>()
            .join(separator)
    };
    (render("; "), render("\0"))
}

/// `proxy.header_contract.COOKIE_NAME_RE`.
pub fn cookie_name_ok(name: &str) -> bool {
    (1..=128).contains(&name.chars().count())
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "!#$%&'*+.^_`|~-".contains(c))
}

/// `reader_session._parse_cookie_header`; `Err` is `BrokerRejected`.
pub fn reader_cookie_header(raw: &str) -> Result<Vec<(String, String)>, CookieRejected> {
    if raw.chars().count() > 16_384 || raw.chars().any(CONTROL) {
        return Err(CookieRejected);
    }
    let mut parsed: Vec<(String, String)> = Vec::new();
    for part in raw.split(';') {
        let item = python_strip(part);
        let Some((name, value)) = item.split_once('=') else {
            continue;
        };
        let name = python_strip(name);
        let mut value = python_strip(value);
        if !cookie_name_ok(name) || parsed.iter().any(|(n, _)| n == name) {
            continue;
        }
        if value.chars().count() >= 2 && value.starts_with('"') && value.ends_with('"') {
            value = &value[1..value.len() - 1];
        }
        if value.is_empty() || value.chars().count() > 8192 || value.chars().any(CONTROL) {
            continue;
        }
        parsed.push((name.to_owned(), value.to_owned()));
    }
    Ok(parsed)
}

/// `binascii.a2b_base64(strict_mode=False)` after the urlsafe translation.
fn python_b64decode(text: &str) -> Option<Vec<u8>> {
    // `_bytes_from_decode_data` rejects any non-ASCII str.
    if !text.is_ascii() {
        return None;
    }
    let mut out = Vec::with_capacity(text.len() / 4 * 3 + 3);
    let (mut quad, mut left, mut pads) = (0u8, 0u8, 0u8);
    for byte in text.bytes() {
        if byte == b'=' {
            if quad >= 2 {
                pads += 1;
                if quad + pads >= 4 {
                    return Some(out);
                }
            }
            continue;
        }
        let value = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' | b'-' => 62,
            b'/' | b'_' => 63,
            _ => continue,
        };
        pads = 0;
        match quad {
            0 => {
                left = value;
                quad = 1;
            }
            1 => {
                out.push((left << 2) | (value >> 4));
                left = value & 0x0f;
                quad = 2;
            }
            2 => {
                out.push((left << 4) | (value >> 2));
                left = value & 0x03;
                quad = 3;
            }
            _ => {
                out.push((left << 6) | value);
                quad = 0;
            }
        }
    }
    (quad == 0).then_some(out)
}

const MAX_PAYLOAD: usize = 65_536;

/// `zlib.decompressobj().decompress(raw, 65536)` requiring `eof` and no
/// unconsumed tail; trailing bytes after the stream are ignored.
fn bounded_inflate(raw: &[u8]) -> Option<Vec<u8>> {
    let mut inflater = flate2::Decompress::new(true);
    let mut out = vec![0u8; MAX_PAYLOAD];
    let mut produced = 0;
    loop {
        let (before_in, before_out) = (inflater.total_in(), inflater.total_out());
        let status = inflater
            .decompress(
                &raw[before_in as usize..],
                &mut out[produced..],
                flate2::FlushDecompress::Sync,
            )
            .ok()?;
        produced = inflater.total_out() as usize;
        if status == flate2::Status::StreamEnd {
            out.truncate(produced);
            return Some(out);
        }
        let progressed = inflater.total_in() != before_in || inflater.total_out() != before_out;
        if produced == MAX_PAYLOAD || inflater.total_in() as usize == raw.len() || !progressed {
            // Output limit reached (unconsumed tail) or input exhausted
            // before the end of stream: not `eof`.
            return None;
        }
    }
}

/// A cookie payload value decoded with Python `json.loads` semantics.
///
/// serde_json's `Value` cannot represent what Python accepts here
/// (non-finite floats, integers beyond u64, lone surrogates), and
/// callers only observe acceptance and the extracted user id, so the
/// payload preserves those Python values directly: integers as exact
/// decimal text normalized like `str(int)`, strings as code points
/// with lone surrogates retained, as Python retains them.
#[derive(Debug, Clone, PartialEq)]
pub enum CookiePayload {
    Null,
    Bool(bool),
    Int(String),
    Float(f64),
    Str(Vec<u32>),
    Array(Vec<CookiePayload>),
    /// Source-order entries including duplicates; the last value for a
    /// key wins, exactly as Python's `json.loads` dict construction.
    Object(Vec<(Vec<u32>, CookiePayload)>),
}

impl CookiePayload {
    /// Last value for `key`, as a Python dict lookup after `json.loads`.
    pub fn get(&self, key: &str) -> Option<&CookiePayload> {
        let CookiePayload::Object(entries) = self else {
            return None;
        };
        let key: Vec<u32> = key.chars().map(|c| c as u32).collect();
        entries
            .iter()
            .rev()
            .find(|(k, _)| *k == key)
            .map(|(_, v)| v)
    }
}

/// Python's C scanner fails with `RecursionError` (caught by the
/// reference as a rejection) once nesting exceeds the interpreter
/// recursion limit minus the caller's stack depth: 993 nested
/// containers from a shallow `_signed_cookie_payload` call, 990
/// through the differential harness's extra frames. Rust fixes that
/// harness boundary; depths within a few of it are stack-dependent
/// in Python itself.
const MAX_DEPTH: usize = 990;

/// Python 3.11 `int()` string-conversion limit; the C scanner's
/// `parse_int` raises `ValueError` past 4300 digits.
const MAX_INT_DIGITS: usize = 4300;

/// Bounded parser for exactly the JSON `json.loads` accepts on the
/// size-bounded payload text: `NaN`/`Infinity`/`-Infinity`, float
/// overflow to infinity, arbitrary-precision ints (to the digit
/// limit), lone-surrogate escapes, duplicate keys (last wins), and
/// only space/tab/LF/CR whitespace with no trailing data.
struct PayloadParser {
    chars: Vec<char>,
    pos: usize,
}

impl PayloadParser {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }

    fn peek_at(&self, offset: usize) -> Option<char> {
        self.chars.get(self.pos + offset).copied()
    }

    fn bump(&mut self) -> Option<char> {
        let c = self.peek()?;
        self.pos += 1;
        Some(c)
    }

    fn skip_ws(&mut self) {
        while matches!(self.peek(), Some(' ' | '\t' | '\n' | '\r')) {
            self.pos += 1;
        }
    }

    fn eat_literal(&mut self, literal: &str) -> Option<()> {
        let lit: Vec<char> = literal.chars().collect();
        if self.chars.get(self.pos..self.pos + lit.len()) == Some(lit.as_slice()) {
            self.pos += lit.len();
            Some(())
        } else {
            None
        }
    }

    fn hex4(&mut self) -> Option<u32> {
        let mut value = 0u32;
        for _ in 0..4 {
            value = value * 16 + self.bump()?.to_digit(16)?;
        }
        Some(value)
    }

    fn parse_top(&mut self) -> Option<CookiePayload> {
        self.skip_ws();
        let value = self.parse_value(0)?;
        self.skip_ws();
        (self.pos == self.chars.len()).then_some(value)
    }

    fn parse_value(&mut self, depth: usize) -> Option<CookiePayload> {
        match self.peek()? {
            '{' => {
                if depth >= MAX_DEPTH {
                    return None;
                }
                self.bump();
                self.parse_object(depth + 1)
            }
            '[' => {
                if depth >= MAX_DEPTH {
                    return None;
                }
                self.bump();
                self.parse_array(depth + 1)
            }
            '"' => Some(CookiePayload::Str(self.parse_string()?)),
            't' => {
                self.eat_literal("true")?;
                Some(CookiePayload::Bool(true))
            }
            'f' => {
                self.eat_literal("false")?;
                Some(CookiePayload::Bool(false))
            }
            'n' => {
                self.eat_literal("null")?;
                Some(CookiePayload::Null)
            }
            'N' => {
                self.eat_literal("NaN")?;
                Some(CookiePayload::Float(f64::NAN))
            }
            'I' => {
                self.eat_literal("Infinity")?;
                Some(CookiePayload::Float(f64::INFINITY))
            }
            '-' | '0'..='9' => self.parse_number(),
            _ => None,
        }
    }

    fn parse_number(&mut self) -> Option<CookiePayload> {
        let start = self.pos;
        if self.peek() == Some('-') {
            self.pos += 1;
            if self.eat_literal("Infinity").is_some() {
                return Some(CookiePayload::Float(f64::NEG_INFINITY));
            }
        }
        match self.peek()? {
            '0' => self.pos += 1,
            '1'..='9' => {
                while matches!(self.peek(), Some('0'..='9')) {
                    self.pos += 1;
                }
            }
            _ => return None,
        }
        let mut is_float = false;
        if self.peek() == Some('.') {
            is_float = true;
            self.pos += 1;
            if !matches!(self.peek(), Some('0'..='9')) {
                return None;
            }
            while matches!(self.peek(), Some('0'..='9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some('e' | 'E')) {
            is_float = true;
            self.pos += 1;
            if matches!(self.peek(), Some('+' | '-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some('0'..='9')) {
                return None;
            }
            while matches!(self.peek(), Some('0'..='9')) {
                self.pos += 1;
            }
        }
        let token: String = self.chars[start..self.pos].iter().collect();
        if is_float {
            // Grammar-validated token; Rust parsing is correctly
            // rounded and overflows to infinity like Python `float()`.
            token.parse::<f64>().ok().map(CookiePayload::Float)
        } else {
            let digits = token.strip_prefix('-').unwrap_or(&token);
            if digits.len() > MAX_INT_DIGITS {
                return None;
            }
            let normalized = if token == "-0" { "0".to_owned() } else { token };
            Some(CookiePayload::Int(normalized))
        }
    }

    fn parse_string(&mut self) -> Option<Vec<u32>> {
        if self.bump() != Some('"') {
            return None;
        }
        let mut units = Vec::new();
        loop {
            match self.bump()? {
                '"' => return Some(units),
                '\\' => {
                    let escaped = self.bump()?;
                    let simple = match escaped {
                        '"' => Some('"'),
                        '\\' => Some('\\'),
                        '/' => Some('/'),
                        'b' => Some('\u{8}'),
                        'f' => Some('\u{c}'),
                        'n' => Some('\n'),
                        'r' => Some('\r'),
                        't' => Some('\t'),
                        _ => None,
                    };
                    if let Some(c) = simple {
                        units.push(c as u32);
                        continue;
                    }
                    if escaped != 'u' {
                        return None;
                    }
                    let unit = self.hex4()?;
                    if (0xD800..=0xDBFF).contains(&unit)
                        && self.peek() == Some('\\')
                        && self.peek_at(1) == Some('u')
                    {
                        // Combine only a following low-surrogate escape.
                        // Anything else is processed fresh by this loop,
                        // matching the C scanner (including its rejection
                        // of an invalid following escape).
                        let save = self.pos;
                        self.pos += 2;
                        match self.hex4() {
                            Some(low) if (0xDC00..=0xDFFF).contains(&low) => {
                                units.push(0x1_0000 + ((unit - 0xD800) << 10) + (low - 0xDC00));
                                continue;
                            }
                            _ => self.pos = save,
                        }
                    }
                    units.push(unit);
                }
                c if (c as u32) < 0x20 => return None,
                c => units.push(c as u32),
            }
        }
    }

    fn parse_array(&mut self, depth: usize) -> Option<CookiePayload> {
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(']') {
            self.pos += 1;
            return Some(CookiePayload::Array(items));
        }
        loop {
            self.skip_ws();
            items.push(self.parse_value(depth)?);
            self.skip_ws();
            match self.bump()? {
                ',' => continue,
                ']' => return Some(CookiePayload::Array(items)),
                _ => return None,
            }
        }
    }

    fn parse_object(&mut self, depth: usize) -> Option<CookiePayload> {
        let mut entries = Vec::new();
        self.skip_ws();
        if self.peek() == Some('}') {
            self.pos += 1;
            return Some(CookiePayload::Object(entries));
        }
        loop {
            self.skip_ws();
            let key = self.parse_string()?;
            self.skip_ws();
            if self.bump() != Some(':') {
                return None;
            }
            self.skip_ws();
            let value = self.parse_value(depth)?;
            entries.push((key, value));
            self.skip_ws();
            match self.bump()? {
                ',' => continue,
                '}' => return Some(CookiePayload::Object(entries)),
                _ => return None,
            }
        }
    }
}

/// `_signed_cookie_payload`: the unverified JSON payload, if decodable
/// under Python `json.loads` rules (see [`CookiePayload`]).
pub fn signed_cookie_payload(value: &str) -> Option<CookiePayload> {
    let (compressed, rest) = match value.strip_prefix('.') {
        Some(rest) => (true, rest),
        None => (false, value),
    };
    let segment = rest.split('.').next().unwrap_or("");
    if segment.is_empty() {
        return None;
    }
    let padding = (4 - segment.chars().count() % 4) % 4;
    let mut raw = python_b64decode(&format!("{segment}{}", "=".repeat(padding)))?;
    if compressed {
        raw = bounded_inflate(&raw)?;
    }
    if raw.len() > MAX_PAYLOAD {
        return None;
    }
    let text = std::str::from_utf8(&raw).ok()?;
    PayloadParser {
        chars: text.chars().collect(),
        pos: 0,
    }
    .parse_top()
}

/// `_cwa_cookie_user`: the CWA user id one session/remember cookie claims.
pub fn cwa_cookie_user(name: &str, value: &str) -> Option<String> {
    let payload = signed_cookie_payload(value)?;
    let user = payload.get(if name == "session" {
        "_user_id"
    } else {
        "user"
    })?;
    // Python rejects bool before the int check and accepts only int
    // or str, then matches `str(user)` against
    // `_CWA_USER_ID_RE = ^[1-9][0-9]{0,18}$`.
    let text: Vec<u32> = match user {
        CookiePayload::Str(units) => units.to_vec(),
        CookiePayload::Int(decimal) => decimal.bytes().map(u32::from).collect(),
        _ => return None,
    };
    if text.is_empty()
        || text.len() > 19
        || !(0x31..=0x39).contains(&text[0])
        || !text.iter().all(|u| (0x30..=0x39).contains(u))
    {
        return None;
    }
    let mut id = String::with_capacity(text.len());
    for unit in text {
        id.push(char::from_u32(unit)?);
    }
    Some(id)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn b64url(data: &[u8]) -> String {
        const ALPHABET: &[u8; 64] =
            b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
        let mut out = String::new();
        for chunk in data.chunks(3) {
            let bytes = [
                chunk[0],
                chunk.get(1).copied().unwrap_or(0),
                chunk.get(2).copied().unwrap_or(0),
            ];
            let n = u32::from_be_bytes([0, bytes[0], bytes[1], bytes[2]]);
            out.push(ALPHABET[((n >> 18) & 63) as usize] as char);
            out.push(ALPHABET[((n >> 12) & 63) as usize] as char);
            if chunk.len() > 1 {
                out.push(ALPHABET[((n >> 6) & 63) as usize] as char);
            }
            if chunk.len() > 2 {
                out.push(ALPHABET[(n & 63) as usize] as char);
            }
        }
        out
    }

    fn cookie(json: &str) -> String {
        b64url(json.as_bytes())
    }

    fn compressed_cookie(json: &str) -> String {
        let mut encoder =
            flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::default());
        encoder.write_all(json.as_bytes()).unwrap();
        format!(".{}", b64url(&encoder.finish().unwrap()))
    }

    fn payload(json: &str) -> Option<CookiePayload> {
        signed_cookie_payload(&cookie(json))
    }

    fn user(json: &str) -> Option<String> {
        cwa_cookie_user("session", &cookie(json))
    }

    fn field_bits(payload: &CookiePayload, key: &str) -> u64 {
        match payload.get(key) {
            Some(CookiePayload::Float(value)) => value.to_bits(),
            other => panic!("expected float field {key}, got {other:?}"),
        }
    }

    #[test]
    fn python_float_extensions_do_not_hide_the_user() {
        for (json, bits) in [
            (r#"{"_user_id": 123, "x": NaN}"#, f64::NAN.to_bits()),
            (
                r#"{"_user_id": 123, "x": Infinity}"#,
                f64::INFINITY.to_bits(),
            ),
            (
                r#"{"_user_id": 123, "x": -Infinity}"#,
                f64::NEG_INFINITY.to_bits(),
            ),
            (r#"{"_user_id": 123, "x": 1e400}"#, f64::INFINITY.to_bits()),
            (
                r#"{"_user_id": 123, "x": -1e400}"#,
                f64::NEG_INFINITY.to_bits(),
            ),
        ] {
            assert_eq!(user(json).as_deref(), Some("123"), "{json}");
            assert_eq!(field_bits(&payload(json).unwrap(), "x"), bits, "{json}");
        }
        assert_eq!(
            cwa_cookie_user("remember_token", &cookie(r#"{"user": 456, "x": NaN}"#)),
            Some("456".to_owned())
        );
        // The compressed (`.`-prefixed) form takes the same path.
        let compressed = compressed_cookie(r#"{"_user_id": 123, "x": NaN}"#);
        assert_eq!(
            cwa_cookie_user("session", &compressed).as_deref(),
            Some("123")
        );
    }

    #[test]
    fn lone_surrogate_other_field_does_not_hide_the_user() {
        let json = r#"{"_user_id": 123, "x": "\ud800"}"#;
        assert_eq!(user(json).as_deref(), Some("123"));
        assert_eq!(
            payload(json).unwrap().get("x"),
            Some(&CookiePayload::Str(vec![0xD800]))
        );
    }

    #[test]
    fn big_ints_are_exact_and_user_ids_follow_python_str() {
        for (json, digits) in [
            (r#"{"x": 18446744073709551616}"#, "18446744073709551616"),
            (
                r#"{"x": 123456789012345678901234567890}"#,
                "123456789012345678901234567890",
            ),
            (
                r#"{"x": -123456789012345678901234567890}"#,
                "-123456789012345678901234567890",
            ),
        ] {
            assert_eq!(
                payload(json).unwrap().get("x"),
                Some(&CookiePayload::Int(digits.to_owned())),
                "{json}"
            );
        }
        assert_eq!(
            user(r#"{"_user_id": 123, "x": 123456789012345678901234567890}"#).as_deref(),
            Some("123")
        );
        // `str(user)` matched against ^[1-9][0-9]{0,18}$: 19 digits
        // pass even past i64/u64, 20+ digits never do, sign never does.
        for (json, expected) in [
            (
                r#"{"_user_id": 9223372036854775807}"#,
                Some("9223372036854775807"),
            ),
            (
                r#"{"_user_id": 9999999999999999999}"#,
                Some("9999999999999999999"),
            ),
            (r#"{"_user_id": 12345678901234567890}"#, None),
            (r#"{"_user_id": 18446744073709551615}"#, None),
            (r#"{"_user_id": 123456789012345678901234567890}"#, None),
            (r#"{"_user_id": -5}"#, None),
            (r#"{"_user_id": -0}"#, None),
        ] {
            assert_eq!(user(json).as_deref(), expected, "{json}");
        }
        assert_eq!(payload("-0"), Some(CookiePayload::Int("0".to_owned())));
    }

    #[test]
    fn user_id_types_match_python() {
        for (json, expected) in [
            (r#"{"_user_id": 123}"#, Some("123")),
            (r#"{"_user_id": "456"}"#, Some("456")),
            (
                r#"{"_user_id": "9999999999999999999"}"#,
                Some("9999999999999999999"),
            ),
            (r#"{"_user_id": true}"#, None),
            (r#"{"_user_id": false}"#, None),
            (r#"{"_user_id": 100.0}"#, None),
            (r#"{"_user_id": 1e2}"#, None),
            (r#"{"_user_id": NaN}"#, None),
            (r#"{"_user_id": null}"#, None),
            (r#"{"_user_id": [123]}"#, None),
            (r#"{"_user_id": {"x": 1}}"#, None),
            (r#"{"_user_id": 0}"#, None),
            (r#"{"_user_id": "0"}"#, None),
            (r#"{"_user_id": "0123"}"#, None),
            (r#"{"_user_id": ""}"#, None),
            (r#"{"_user_id": "12345678901234567890"}"#, None),
            (r#"{"_user_id": "12a3"}"#, None),
            (r#"{"_user_id": " 123"}"#, None),
            (r#"{"_user_id": "\ud800"}"#, None),
            (r#"{"x": 123}"#, None),
        ] {
            assert_eq!(user(json).as_deref(), expected, "{json}");
        }
        // Only the exact name "session" selects "_user_id"; every
        // other name (including "Session") selects "user".
        for (name, json, expected) in [
            ("remember_token", r#"{"user": 456}"#, Some("456")),
            ("session", r#"{"user": 456}"#, None),
            ("remember_token", r#"{"_user_id": 123}"#, None),
            ("Session", r#"{"_user_id": 123}"#, None),
            ("Session", r#"{"user": 7}"#, Some("7")),
            ("", r#"{"user": 7}"#, Some("7")),
        ] {
            assert_eq!(
                cwa_cookie_user(name, &cookie(json)).as_deref(),
                expected,
                "{name} {json}"
            );
        }
        // Non-object payloads decode but claim no user. JSON null is
        // Some(Null) here where Python's result is indistinguishable
        // from rejection (both drivers canonicalize it to "null").
        for json in ["[1, 2]", "\"123\"", "123", "true"] {
            assert_eq!(user(json), None, "{json}");
            assert!(payload(json).is_some(), "{json}");
        }
        assert_eq!(payload("null"), Some(CookiePayload::Null));
        assert_eq!(user("null"), None);
    }

    #[test]
    fn duplicate_keys_keep_the_last_value() {
        assert_eq!(
            user(r#"{"_user_id": 111, "_user_id": 222}"#).as_deref(),
            Some("222")
        );
        assert_eq!(user(r#"{"_user_id": 222, "_user_id": "bad"}"#), None);
        assert_eq!(
            payload(r#"{"x": NaN, "x": 1}"#).unwrap().get("x"),
            Some(&CookiePayload::Int("1".to_owned()))
        );
        // Keys compare after escape decoding, including an escaped underscore.
        assert_eq!(
            user("{\"_user_id\": 111, \"_user\\u005fid\": 222}").as_deref(),
            Some("222")
        );
        assert_eq!(
            cwa_cookie_user("remember_token", &cookie(r#"{"user": "3", "user": "4"}"#)).as_deref(),
            Some("4")
        );
    }

    #[test]
    fn whitespace_and_trailing_data_match_json_loads() {
        assert_eq!(
            user(" \t\n\r{\"_user_id\": 123}\r\n\t ").as_deref(),
            Some("123")
        );
        assert!(payload("{\"x\": 1} ").is_some());
        for json in [
            "\u{b}{\"_user_id\": 123}",
            "\u{a0}{\"_user_id\": 123}",
            "\u{feff}{\"_user_id\": 123}",
            "{\"x\": 1} trailing",
            "{\"x\": 1}2",
            "",
            " \t\n",
        ] {
            assert_eq!(payload(json), None, "{json:?}");
        }
    }

    #[test]
    fn nesting_depth_matches_the_python_recursion_rejection() {
        let nested = |depth: usize| format!("{}{}", "[".repeat(depth), "]".repeat(depth));
        // Past serde_json's old 128 limit, Python still accepts.
        assert!(payload(&nested(200)).is_some());
        assert!(payload(&nested(MAX_DEPTH)).is_some());
        assert_eq!(payload(&nested(MAX_DEPTH + 1)), None);
        assert_eq!(payload(&nested(5000)), None);
        // The top-level object counts as one container level.
        let wrapped = |depth: usize| format!("{{\"_user_id\": 123, \"x\": {}}}", nested(depth));
        assert_eq!(user(&wrapped(MAX_DEPTH - 1)).as_deref(), Some("123"));
        assert_eq!(user(&wrapped(MAX_DEPTH)), None);
    }

    #[test]
    fn string_escapes_and_surrogate_pairing_match_python() {
        for (json, units) in [
            (r#""\ud800""#, vec![0xD800]),
            (r#""\udc00""#, vec![0xDC00]),
            (r#""\ud800\udc00""#, vec![0x10000]),
            (r#""\ud83d\ude00""#, vec![0x1F600]),
            (r#""\ud800\u0041""#, vec![0xD800, 0x41]),
            (r#""\ud800\ud800\udc00""#, vec![0xD800, 0x10000]),
            (r#""\ud800x""#, vec![0xD800, 0x78]),
            (r#""\udc00\ud800""#, vec![0xDC00, 0xD800]),
            (
                r#""\"\\\/\b\f\n\r\t""#,
                vec![0x22, 0x5C, 0x2F, 0x8, 0xC, 0xA, 0xD, 0x9],
            ),
            ("\"😀\"", vec![0x1F600]),
            ("\"a\u{7f}b\"", vec![0x61, 0x7F, 0x62]),
        ] {
            assert_eq!(payload(json), Some(CookiePayload::Str(units)), "{json}");
        }
        for json in [
            r#""\x""#,
            r#""\u00g0""#,
            r#""\ud800\uXYZW""#,
            "\"a\nb\"",
            "\"a\u{1}b\"",
            "\"abc",
            "'single'",
            "\"abc\\",
        ] {
            assert_eq!(payload(json), None, "{json:?}");
        }
        // Escaped keys decode before lookup, including an escaped `i`.
        assert_eq!(user("{\"_user_\\u0069d\": 123}").as_deref(), Some("123"));
    }

    #[test]
    fn number_grammar_and_float_bits_match_python() {
        let bits = |json: &str| match payload(json) {
            Some(CookiePayload::Float(value)) => value.to_bits(),
            other => panic!("{json}: {other:?}"),
        };
        assert_eq!(bits("1E2"), 100.0f64.to_bits());
        assert_eq!(bits("-0.0"), 0x8000_0000_0000_0000);
        assert_eq!(bits("1e-400"), 0.0f64.to_bits());
        assert_eq!(bits("-1e-400"), 0x8000_0000_0000_0000);
        assert_eq!(bits("0e999999999"), 0.0f64.to_bits());
        assert_eq!(bits("1e999999999999999999999"), f64::INFINITY.to_bits());
        assert_eq!(bits("0.1"), 0x3FB9_9999_9999_999A);
        for json in [
            "01",
            "+1",
            ".5",
            "1.",
            "1e",
            "1e+",
            "-",
            "-NaN",
            "nan",
            "infinity",
            "Infinityx",
            "NaNx",
            "nulll",
            "tru",
            "[01]",
            "[1,]",
            "{\"x\": 1,}",
            "{x: 1}",
            "{\"x\" 1}",
            "{\"x\":}",
        ] {
            assert_eq!(payload(json), None, "{json}");
        }
    }

    #[test]
    fn int_digit_limit_matches_python() {
        let at_limit = "9".repeat(MAX_INT_DIGITS);
        assert_eq!(
            payload(&at_limit),
            Some(CookiePayload::Int(at_limit.clone()))
        );
        assert_eq!(payload(&"9".repeat(MAX_INT_DIGITS + 1)), None);
        assert_eq!(
            payload(&format!("-{}", "9".repeat(MAX_INT_DIGITS + 1))),
            None
        );
        // Floats have no digit limit; the value overflows to infinity.
        assert_eq!(
            payload(&format!("{}.0", "9".repeat(5000))),
            Some(CookiePayload::Float(f64::INFINITY))
        );
    }

    #[test]
    fn payload_bounds_and_decoding_match_python() {
        // Invalid UTF-8 and a BOM-prefixed payload are rejected.
        assert_eq!(signed_cookie_payload(&b64url(b"\xff\xfe{}")), None);
        assert_eq!(signed_cookie_payload(&b64url(b"\xef\xbb\xbf{}")), None);
        // Past MAX_PAYLOAD the reference rejects before parsing.
        let oversized = format!("\"{}\"", "a".repeat(MAX_PAYLOAD + 1));
        assert_eq!(payload(&oversized), None);
        // A compressed payload may inflate to exactly MAX_PAYLOAD, not past it.
        let exact = format!("\"{}\"", "a".repeat(MAX_PAYLOAD - 2));
        assert!(signed_cookie_payload(&compressed_cookie(&exact)).is_some());
        let over = format!("\"{}\"", "a".repeat(MAX_PAYLOAD - 1));
        assert_eq!(signed_cookie_payload(&compressed_cookie(&over)), None);
        for value in ["", ".", ".."] {
            assert_eq!(signed_cookie_payload(value), None, "{value:?}");
        }
    }

    #[test]
    fn selected_simple_cookies_precheck_and_order() {
        let names = ["session", "remember_token"];
        // Configured order wins over header order; empty coded values skip.
        assert_eq!(
            selected_simple_cookies("remember_token=b; session=a", &names),
            Ok(vec![
                ("session".to_owned(), "a".to_owned()),
                ("remember_token".to_owned(), "b".to_owned()),
            ])
        );
        assert_eq!(
            selected_simple_cookies("session=; remember_token=b", &names),
            Ok(vec![("remember_token".to_owned(), "b".to_owned())])
        );
        for raw in [
            "".to_owned(),
            "other=x".to_owned(),
            "session=a\tb".to_owned(),
            format!("session={}", "x".repeat(8192)),
        ] {
            assert_eq!(selected_simple_cookies(&raw, &names), Err(CookieRejected));
        }
        assert!(selected_simple_cookies(&format!("session={}", "x".repeat(8184)), &names).is_ok());
    }

    #[test]
    fn selected_cookie_pair_renders_both_joins() {
        let selected = vec![
            ("session".to_owned(), "a".to_owned()),
            ("remember_token".to_owned(), "b".to_owned()),
        ];
        assert_eq!(
            selected_cookie_pair(&selected),
            (
                "session=a; remember_token=b".to_owned(),
                "session=a\0remember_token=b".to_owned()
            )
        );
        assert_eq!(
            selected_cookie_pair(&selected[..1]),
            ("session=a".to_owned(), "session=a".to_owned())
        );
        assert_eq!(selected_cookie_pair(&[]), (String::new(), String::new()));
    }

    #[test]
    fn ordered_cookie_header_uses_name_order() {
        let cookies = vec![
            ("remember_token".to_owned(), "b".to_owned()),
            ("session".to_owned(), "a".to_owned()),
        ];
        assert_eq!(
            ordered_cookie_header(&cookies, &["session", "remember_token"]).as_deref(),
            Some("session=a; remember_token=b")
        );
        assert_eq!(ordered_cookie_header(&cookies, &["other"]), None);
        assert_eq!(ordered_cookie_header(&[], &["session"]), None);
    }
}
