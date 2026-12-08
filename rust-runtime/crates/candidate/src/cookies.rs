//! Reference cookie readers. Header text is latin-1 (one char per byte), as
//! Gunicorn/Werkzeug present it to the frozen Python reference.
//!
//! * [`simple_cookie`] is Python 3.11 `http.cookies.SimpleCookie.load`, used
//!   by `cwa_session` cookie selection.
//! * [`reader_cookie_header`] is `reader_session._parse_cookie_header`.
//! * [`cwa_cookie_user`] decodes an (unverified) Flask session or
//!   remember-me payload exactly as `reader_session._cwa_cookie_user`.
use crate::persistence::python_strip;
use serde_json::Value;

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

/// `_signed_cookie_payload`: the unverified JSON payload, if decodable.
pub fn signed_cookie_payload(value: &str) -> Option<Value> {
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
    serde_json::from_slice(&raw).ok()
}

/// `_cwa_cookie_user`: the CWA user id one session/remember cookie claims.
pub fn cwa_cookie_user(name: &str, value: &str) -> Option<String> {
    let payload = signed_cookie_payload(value)?;
    let user = payload.as_object()?.get(if name == "session" {
        "_user_id"
    } else {
        "user"
    })?;
    let user = match user {
        Value::String(text) => text.clone(),
        Value::Number(number) if number.is_i64() || number.is_u64() => number.to_string(),
        _ => return None,
    };
    let bytes = user.as_bytes();
    (matches!(bytes.first(), Some(b'1'..=b'9'))
        && bytes.len() <= 19
        && bytes.iter().all(u8::is_ascii_digit))
    .then_some(user)
}
