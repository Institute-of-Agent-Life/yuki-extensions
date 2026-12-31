//! The deployment's .env: read as upstream reads it, and merged line by line so that comments,
//! unknown keys and their order stay.
use crate::Error;
use std::{fs, path::Path};

/// Role settings that SOUL.md and the character record replaced. A merge drops them.
const RETIRED: [&str; 5] = [
    "SYSTEM_PROMPT",
    "SYSTEM_PROMPT_FILE",
    "BOT_PERSONA_FILE",
    "YUKI_PERSONA_FILE",
    "BOT_DISPLAY_NAME",
];

/// Settings by upper-case name, in the order they were first set.
#[derive(Default)]
pub(super) struct Values(Vec<(String, String)>);

impl Values {
    /// An absent setting reads as an empty one.
    pub(super) fn get(&self, name: &str) -> &str {
        self.0
            .iter()
            .find(|(key, _)| key == name)
            .map_or("", |(_, value)| value)
    }

    pub(super) fn iter(&self) -> impl Iterator<Item = (&str, &str)> {
        self.0
            .iter()
            .map(|(name, value)| (name.as_str(), value.as_str()))
    }

    pub(super) fn set(&mut self, name: &str, value: &str) {
        match self.0.iter_mut().find(|(key, _)| key == name) {
            Some((_, old)) => *old = value.to_owned(),
            None => self.0.push((name.to_owned(), value.to_owned())),
        }
    }
}

/// Lines, except that an assignment whose quoted value spans several lines is one entry: a line
/// inside it that looks like a setting is not one.
pub(super) struct Document {
    text: String,
    entries: Vec<String>,
}

/// The indentation with any `export`, the key and everything after `=`.
fn assignment(line: &str) -> Option<(&str, &str, &str)> {
    let mut body = line.trim_start();
    if let Some(rest) = body.strip_prefix("export")
        && rest.starts_with(char::is_whitespace)
    {
        body = rest.trim_start();
    }
    let (key, raw) = body.split_once('=')?;
    let mut bytes = key.bytes();
    let named = bytes
        .next()
        .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_');
    named.then(|| (&line[..line.len() - body.len()], key, raw))
}

/// The value and, from the blanks before its `#`, an inline comment.
fn split_comment(value: &str) -> (&str, &str) {
    let mut quote = None;
    let mut escaped = false;
    let mut previous: Option<char> = None;
    for (index, c) in value.char_indices() {
        let before = previous.replace(c);
        if escaped {
            escaped = false;
        } else if c == '\\' && quote == Some('"') {
            escaped = true;
        } else if let Some(open) = quote {
            if c == open {
                quote = None;
            }
        } else if c == '"' || c == '\'' {
            quote = Some(c);
        } else if c == '#' && before.is_some_and(char::is_whitespace) {
            let head = value[..index].trim_end();
            return (head, &value[head.len()..]);
        }
    }
    (value, "")
}

fn decode(raw: &str) -> String {
    let value = split_comment(raw).0.trim();
    let inner = |quote: char| {
        value
            .strip_prefix(quote)
            .and_then(|rest| rest.strip_suffix(quote))
    };
    if let Some(text) = inner('"') {
        // JSON has the same escapes, but writes a line break as one.
        return serde_json::from_str(&value.replace('\n', "\\n"))
            .unwrap_or_else(|_| text.to_owned());
    }
    inner('\'').unwrap_or(value).to_owned()
}

fn encode(value: &str) -> String {
    if value
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"_./:@+,-".contains(&b))
    {
        value.to_owned()
    } else {
        serde_json::Value::from(value).to_string()
    }
}

/// Whether an unescaped `quote` stands in this text.
fn closes(text: &str, quote: char) -> bool {
    let mut escaped = false;
    for c in text.chars() {
        if escaped {
            escaped = false;
        } else if c == '\\' {
            escaped = true;
        } else if c == quote {
            return true;
        }
    }
    false
}

/// The name and raw value of a setting; a dotenv file may have blanks before the `=`.
fn named(line: &str) -> Option<(&str, &str)> {
    let body = line.trim_start();
    let body = body
        .strip_prefix("export")
        .filter(|rest| rest.starts_with(char::is_whitespace))
        .map_or(body, str::trim_start);
    let (key, raw) = body.split_once('=')?;
    let key = key.trim_end();
    (!key.is_empty() && !key.contains(|c: char| c == '#' || c.is_whitespace()))
        .then_some((key, raw))
}

fn retired(entry: &str) -> bool {
    named(entry).is_some_and(|(key, _)| RETIRED.contains(&key.to_ascii_uppercase().as_str()))
}

impl Document {
    /// The saved .env, or the bundle's template before the first installation.
    pub(super) fn load(root: &Path) -> Result<Self, Error> {
        let saved = root.join(".env");
        let source = if saved.is_file() {
            saved
        } else {
            root.join(".env.example")
        };
        if !source.is_file() {
            return Err("部署目录缺少 .env.example".into());
        }
        let text = fs::read_to_string(source).map_err(|_| "无法读取环境变量模板")?;
        Ok(Self::new(&text))
    }

    pub(super) fn new(text: &str) -> Self {
        let lines: Vec<&str> = text.lines().collect();
        let mut entries = Vec::new();
        let mut index = 0;
        while let Some(line) = lines.get(index) {
            let mut end = index + 1;
            if let Some(value) = named(line).map(|(_, raw)| raw.trim_start())
                && let Some(quote) = value.chars().next().filter(|c| matches!(c, '"' | '\''))
                && !closes(&value[1..], quote)
                && let Some(more) = lines[end..].iter().position(|line| closes(line, quote))
            {
                end += more + 1;
            }
            entries.push(lines[index..end].join("\n"));
            index = end;
        }
        Self {
            text: text.to_owned(),
            entries,
        }
    }

    /// Whether the file still holds what was read, so that replacing it loses nobody's change.
    pub(super) fn current(&self, path: &Path) -> bool {
        fs::read_to_string(path).is_ok_and(|text| text == self.text)
    }

    /// The last assignment of a key wins.
    pub(super) fn values(&self) -> Values {
        let mut values = Values::default();
        for (_, key, raw) in self.entries.iter().filter_map(|line| assignment(line)) {
            values.set(&key.to_ascii_uppercase(), &decode(raw));
        }
        values
    }

    /// The first installation's file: every update, without the retired role settings.
    pub(super) fn merge(&self, updates: &Values) -> String {
        Self::render(updates, self.entries.iter().filter(|entry| !retired(entry)))
    }

    /// The same file with one setting given a value. Every other entry stays.
    pub(super) fn with(&self, name: &str, value: &str) -> String {
        let mut updates = Values::default();
        updates.set(name, value);
        Self::render(&updates, self.entries.iter())
    }

    fn render<'a>(updates: &Values, entries: impl Iterator<Item = &'a String>) -> String {
        let updates: Vec<_> = updates
            .0
            .iter()
            .filter(|(key, _)| !RETIRED.contains(&key.as_str()))
            .collect();
        let mut written: Vec<&str> = Vec::new();
        let mut output: Vec<String> = Vec::new();
        for line in entries {
            let found = assignment(line).and_then(|(prefix, key, raw)| {
                let name = key.to_ascii_uppercase();
                let (updated, value) = updates.iter().find(|(updated, _)| *updated == name)?;
                Some((prefix, key, raw, updated.as_str(), value))
            });
            let Some((prefix, key, raw, name, value)) = found else {
                output.push(line.to_owned());
                continue;
            };
            if written.contains(&name) {
                continue;
            }
            let comment = split_comment(raw).1;
            output.push(format!("{prefix}{key}={}{comment}", encode(value)));
            written.push(name);
        }
        let missing: Vec<_> = updates
            .iter()
            .filter(|(key, _)| !written.contains(&key.as_str()))
            .collect();
        if !missing.is_empty() && output.last().is_some_and(|line| !line.is_empty()) {
            output.push(String::new());
        }
        for (key, value) in missing {
            output.push(format!("{key}={}", encode(value)));
        }
        format!("{}\n", output.join("\n").trim_end())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn values_decode_quotes_and_leave_comments_out() {
        let values = Document::new(
            "A=plain # note\nexport B=\"two words # kept\"  # note\nC='single'\nD=\"say \\\"x\\\"\"\nE=a#b\n# F=no\ng=low\nA=last\nH=\"\n",
        )
        .values();
        for (key, value) in [
            ("A", "last"),
            ("B", "two words # kept"),
            ("C", "single"),
            ("D", "say \"x\""),
            ("E", "a#b"),
            ("F", ""),
            ("G", "low"),
            ("H", "\""),
        ] {
            assert_eq!(values.get(key), value, "{key}");
        }
    }

    #[test]
    fn a_merge_changes_named_keys_and_keeps_every_other_line() {
        let source = "# note\nA=1  # why\n export B=2\nUNKNOWN='x y'\nA=3\n";
        let mut updates = Values::default();
        updates.set("A", "two words");
        updates.set("NEW", "9");
        assert_eq!(
            Document::new(source).merge(&updates),
            "# note\nA=\"two words\"  # why\n export B=2\nUNKNOWN='x y'\n\nNEW=9\n"
        );
    }

    #[test]
    fn a_line_inside_a_quoted_value_is_not_a_setting() {
        let source =
            "NOTE=\"first\nBOT_DISPLAY_NAME=inside\nA=inside\n\"  # why\nA=1\nSYSTEM_PROMPT=mine\n";
        let document = Document::new(source);
        let values = document.values();
        assert_eq!(values.get("A"), "1");
        assert_eq!(values.get("BOT_DISPLAY_NAME"), "");
        assert_eq!(
            values.get("NOTE"),
            "first\nBOT_DISPLAY_NAME=inside\nA=inside\n"
        );
        let mut updates = Values::default();
        updates.set("A", "2");
        assert_eq!(
            document.merge(&updates),
            source
                .replace("A=1\n", "A=2\n")
                .replace("SYSTEM_PROMPT=mine\n", "")
        );
        // Outside the first installation a retired setting is not this program's to remove.
        assert_eq!(document.with("B", "3"), format!("{source}\nB=3\n"));
    }

    // Upstream: test_setup_removes_retired_role_sources_including_multiline_values.
    #[test]
    fn retired_role_sources_are_removed_with_their_multiline_values() {
        let document = Document::new(
            "# operator notes\nSYSTEM_PROMPT='private first line\nprivate second line'\nSYSTEM_PROMPT_FILE=old-main.md\nBOT_PERSONA_FILE=old-self.md\nYUKI_PERSONA_FILE=oldest.md\nBOT_DISPLAY_NAME=old-name\nCUSTOM_EXTENSION=keep\n",
        );
        let mut values = document.values();
        values.set("SOUL_FILE", "character/SOUL.md");
        assert_eq!(
            document.merge(&values),
            "# operator notes\nCUSTOM_EXTENSION=keep\n\nSOUL_FILE=character/SOUL.md\n"
        );
    }
}
