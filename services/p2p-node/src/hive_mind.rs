//! Offline-first headline sentiment monitor.
//! Reads one JSON news item per stdin line from a licensed/authorized news adapter.
//! No unauthenticated scraping, and no trading signals are emitted.
use serde_json::Value;
use std::collections::HashSet;
use tokio::io::{self, AsyncBufRead, AsyncBufReadExt, AsyncReadExt, BufReader};

const THRESHOLD: i32 = 3;
/// Hard cap on one headline line, enforced *while* reading: checking
/// the length after `BufReader::lines` returns is too late, because
/// that API allocates until the next newline however far away it is,
/// so a stuck/malicious producer could grow memory without bound.
const MAX_LINE_BYTES: usize = 16 * 1024;
const BULLISH: &[&str] = &["moon", "pump", "breakout", "bullish", "surge", "adoption"];
const BEARISH: &[&str] = &["crash", "dump", "ban", "hack", "bearish", "regulation", "scam"];

#[derive(Debug, PartialEq)]
struct Sentiment { score: i32, keywords: Vec<String> }
fn analyze(text: &str) -> Sentiment {
    // Match whole ASCII-alphanumeric tokens, not substrings like 'banner' => 'ban'.
    let words: HashSet<String> = text.split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|s| !s.is_empty()).map(|s| s.to_ascii_lowercase()).collect();
    let mut score = 0;
    let mut keywords = Vec::new();
    for word in BULLISH {
        if words.contains(*word) { score += 1; keywords.push((*word).into()); }
    }
    for word in BEARISH {
        if words.contains(*word) { score -= 1; keywords.push((*word).into()); }
    }
    Sentiment { score: score.clamp(-10, 10), keywords }
}
fn headline(json: &Value) -> Option<&str> {
    json.get("title").and_then(Value::as_str)
        .or_else(|| json.get("headline").and_then(Value::as_str))
}
#[derive(Debug, PartialEq)]
enum HeadlineLine {
    Line(String),
    Oversized,
    InvalidUtf8,
}

/// Read one line with a hard allocation bound. An oversized line is
/// discarded in bounded chunks so the next line starts clean; it is
/// never buffered whole and never parsed.
async fn read_bounded_line<R: AsyncBufRead + Unpin>(
    reader: &mut R,
) -> io::Result<Option<HeadlineLine>> {
    // +2 leaves room for a CRLF terminator on a maximum-length line.
    let mut buf = Vec::new();
    let read = (&mut *reader)
        .take(MAX_LINE_BYTES as u64 + 2)
        .read_until(b'\n', &mut buf)
        .await?;
    if read == 0 {
        return Ok(None);
    }
    if buf.last() != Some(&b'\n') && buf.len() > MAX_LINE_BYTES + 1 {
        // No terminator within the bound: discard the remainder.
        loop {
            let mut chunk = Vec::new();
            let discarded = (&mut *reader)
                .take(8192)
                .read_until(b'\n', &mut chunk)
                .await?;
            if discarded == 0 || chunk.last() == Some(&b'\n') {
                break;
            }
        }
        return Ok(Some(HeadlineLine::Oversized));
    }
    if buf.last() == Some(&b'\n') {
        buf.pop();
    }
    if buf.last() == Some(&b'\r') {
        buf.pop();
    }
    if buf.len() > MAX_LINE_BYTES {
        return Ok(Some(HeadlineLine::Oversized));
    }
    Ok(Some(match String::from_utf8(buf) {
        Ok(line) => HeadlineLine::Line(line),
        Err(_) => HeadlineLine::InvalidUtf8,
    }))
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("OSIRIS HIVE MIND: reading authorized JSON headlines from stdin");
    let mut reader = BufReader::new(io::stdin());
    loop {
        tokio::select! {
            _ = tokio::signal::ctrl_c() => break,
            line = read_bounded_line(&mut reader) => {
                let line = match line? {
                    Some(HeadlineLine::Line(line)) => line,
                    Some(HeadlineLine::Oversized) => {
                        eprintln!("headline line too long");
                        continue;
                    }
                    Some(HeadlineLine::InvalidUtf8) => {
                        eprintln!("invalid UTF-8 headline");
                        continue;
                    }
                    None => break,
                };
                let Ok(value) = serde_json::from_str::<Value>(&line) else {
                    eprintln!("invalid JSON headline"); continue;
                };
                let Some(title) = headline(&value) else { continue };
                let result = analyze(title);
                if result.score.abs() >= THRESHOLD {
                    println!("headline sentiment score={} keywords={:?} (lexicon heuristic, not a forecast)",
                        result.score, result.keywords);
                }
            }
        }
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn handles_positive_and_negative_headlines() {
        assert_eq!(analyze("Bullish breakout surge adoption").score, 4);
        assert_eq!(analyze("Crash dump hack scam").score, -4);
    }
    #[test]
    fn matches_words_not_substrings_and_deduplicates() {
        assert_eq!(analyze("banner crashing moon moon").score, 1);
        assert_eq!(analyze("REGULATION! ban").score, -2);
    }
    #[test]
    fn bounded_reader_discards_oversized_line_and_resyncs() {
        // Regression: the 16 KiB check used to run only after
        // BufReader::lines had already allocated the whole line.
        let mut input = Vec::new();
        input.extend_from_slice(b"{\"title\":\"moon\"}\r\n");
        input.extend_from_slice(&vec![b'x'; MAX_LINE_BYTES * 4]);
        input.extend_from_slice(b"\n{\"title\":\"crash\"}\n");
        input.extend_from_slice(&vec![b'y'; MAX_LINE_BYTES + 1]);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .expect("runtime");
        runtime.block_on(async {
            let mut reader = BufReader::new(&input[..]);
            assert_eq!(
                read_bounded_line(&mut reader).await.expect("read"),
                Some(HeadlineLine::Line("{\"title\":\"moon\"}".to_string()))
            );
            assert_eq!(
                read_bounded_line(&mut reader).await.expect("read"),
                Some(HeadlineLine::Oversized)
            );
            assert_eq!(
                read_bounded_line(&mut reader).await.expect("read"),
                Some(HeadlineLine::Line("{\"title\":\"crash\"}".to_string()))
            );
            // Oversized final line without a terminator, then EOF.
            assert_eq!(
                read_bounded_line(&mut reader).await.expect("read"),
                Some(HeadlineLine::Oversized)
            );
            assert_eq!(read_bounded_line(&mut reader).await.expect("read"), None);
            // A maximum-length line is still accepted whole.
            let exact = vec![b'a'; MAX_LINE_BYTES];
            let mut reader = BufReader::new(&exact[..]);
            assert_eq!(
                read_bounded_line(&mut reader).await.expect("read"),
                Some(HeadlineLine::Line("a".repeat(MAX_LINE_BYTES)))
            );
            let mut reader = BufReader::new(&b"\xff\xfe\n"[..]);
            assert_eq!(
                read_bounded_line(&mut reader).await.expect("read"),
                Some(HeadlineLine::InvalidUtf8)
            );
        });
    }
    #[test]
    fn rejects_unstructured_news() {
        assert_eq!(headline(&serde_json::json!({"title":"Bullish"})), Some("Bullish"));
        assert_eq!(headline(&serde_json::json!({"other":"data"})), None);
    }
}
