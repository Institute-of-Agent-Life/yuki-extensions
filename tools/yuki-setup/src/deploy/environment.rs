//! The deployment's .env: read as upstream's python-dotenv 1.2.2 reads it, by the one parser that
//! also edits it, so that comments, unknown keys and their order stay.
use crate::Error;
use std::{collections::BTreeMap, fs, path::Path};

/// Role settings that SOUL.md and the character record replaced. A merge drops them.
const RETIRED: [&str; 5] = [
    "SYSTEM_PROMPT",
    "SYSTEM_PROMPT_FILE",
    "BOT_PERSONA_FILE",
    "YUKI_PERSONA_FILE",
    "BOT_DISPLAY_NAME",
];

const OPEN: &str = ".env 有未闭合的引号，无法安全修改；未做任何修改";

/// Python Yuki read these in any case.
fn among(names: &[&str], name: &str) -> bool {
    names.iter().any(|known| known.eq_ignore_ascii_case(name))
}

/// Settings by name, in the order they were first set.
#[derive(Clone, Default)]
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

/// One binding of the file as python-dotenv reads it: `text` is its whole part of the file, with the
/// blank lines before it and its line end. A comment or a line that is no setting has no key.
struct Binding {
    text: String,
    /// The blanks and any `export` before the key.
    prefix: String,
    /// The key as written, with its quotes.
    written: String,
    key: Option<String>,
    /// `None` for a key without `=`, which sets nothing.
    value: Option<String>,
    /// The blanks and the comment after the value, then the line end.
    tail: String,
    /// Its value begins with a quote that its line does not close, and it could not be read.
    open: bool,
}

pub(super) struct Document {
    text: String,
    entries: Vec<Binding>,
}

/// What Python's `\s` matches.
fn space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn blank(c: char) -> bool {
    space(c) && c != '\r' && c != '\n'
}

/// The rest of the file, read as python-dotenv 1.2.2's parser reads it.
struct Reader<'a>(&'a str);

impl<'a> Reader<'a> {
    fn cut(&mut self, length: usize) -> &'a str {
        let (taken, rest) = self.0.split_at(length);
        self.0 = rest;
        taken
    }

    fn take(&mut self, wanted: impl Fn(char) -> bool) -> &'a str {
        self.cut(self.0.find(|c: char| !wanted(c)).unwrap_or(self.0.len()))
    }

    /// The text up to the closing quote, where a quote after a backslash closes nothing unless no
    /// other one does.
    fn quoted(&mut self) -> Option<&'a str> {
        let quote = self.0.chars().next()?;
        let body = &self.0[1..];
        let end = body
            .match_indices(quote)
            .map(|(at, _)| at)
            .find(|at| !body[..*at].ends_with('\\'))
            .or_else(|| body.rfind(quote))?;
        self.cut(end + 2);
        Some(&body[..end])
    }

    fn key(&mut self) -> Option<(&'a str, Option<String>)> {
        if self.0.starts_with('#') {
            return Some(("", None));
        }
        if self.0.starts_with('\'') {
            let end = self.0[1..].find('\'').filter(|end| *end > 0)?;
            let written = self.cut(end + 2);
            return Some((written, Some(written[1..=end].to_owned())));
        }
        let written = self.take(|c| c != '=' && c != '#' && !space(c));
        (!written.is_empty()).then(|| (written, Some(written.to_owned())))
    }

    fn value(&mut self) -> Option<String> {
        let value = match self.0.chars().next() {
            Some('\'') => unescape(self.quoted()?, "\\'"),
            Some('"') => unescape(self.quoted()?, "\\'\"abfnrtv"),
            _ => {
                let line = self.0.find(['\r', '\n']).unwrap_or(self.0.len());
                let line = &self.0[..line];
                let end = line
                    .match_indices('#')
                    .map(|(at, _)| at)
                    .find(|at| line[..*at].ends_with(space))
                    .unwrap_or(line.len());
                self.cut(line[..end].trim_end_matches(space).len())
                    .to_owned()
            }
        };
        // Python reads the file with every line end as one character.
        Some(value.replace("\r\n", "\n").replace('\r', "\n"))
    }

    fn line_end(&mut self) -> bool {
        self.take(blank);
        let length = match self.0.as_bytes() {
            [b'\r', b'\n', ..] => 2,
            [b'\r' | b'\n', ..] => 1,
            [] => 0,
            _ => return false,
        };
        self.cut(length);
        true
    }

    /// `None` for a line that is no setting; then the reader stands where that showed.
    fn setting(&mut self) -> Option<Binding> {
        let start = self.0;
        self.take(space);
        if let Some(rest) = self.0.strip_prefix("export")
            && rest.starts_with(blank)
        {
            self.0 = rest;
            self.take(blank);
        }
        let prefix = &start[..start.len() - self.0.len()];
        let (written, key) = if self.0.is_empty() {
            ("", None)
        } else {
            self.key()?
        };
        let before = self.0;
        self.take(blank);
        let mut tail = before;
        let mut value = None;
        if self.0.starts_with('=') {
            self.cut(1);
            self.take(blank);
            value = Some(self.value()?);
            tail = self.0;
        }
        let rest = self.0;
        self.take(blank);
        if self.0.starts_with('#') {
            self.take(|c| c != '\r' && c != '\n');
        } else {
            self.0 = rest;
        }
        self.line_end().then(|| Binding {
            text: start[..start.len() - self.0.len()].to_owned(),
            prefix: prefix.to_owned(),
            written: written.to_owned(),
            key,
            value,
            tail: tail[..tail.len() - self.0.len()].to_owned(),
            open: false,
        })
    }

    fn binding(&mut self) -> Binding {
        let start = self.0;
        self.setting().unwrap_or_else(|| {
            self.take(|c| c != '\r' && c != '\n');
            self.line_end();
            let text = &start[..start.len() - self.0.len()];
            Binding {
                open: unclosed(text),
                text: text.to_owned(),
                prefix: String::new(),
                written: String::new(),
                key: None,
                value: None,
                tail: String::new(),
            }
        })
    }
}

/// Whether the first line sets a value that begins with a quote and does not end it.
fn unclosed(text: &str) -> bool {
    let line = text.trim_start_matches(space).split(['\r', '\n']).next();
    line.and_then(|line| line.split_once('='))
        .is_some_and(|(_, value)| {
            let value = value.trim_start_matches(blank);
            value.starts_with(['"', '\'']) && Reader(value).quoted().is_none()
        })
}

/// `known` are the characters a backslash changes; before any other it is itself.
fn unescape(text: &str, known: &str) -> String {
    let mut output = String::new();
    let mut rest = text.chars();
    while let Some(c) = rest.next() {
        let next = rest.clone().next().filter(|next| known.contains(*next));
        let (true, Some(next)) = (c == '\\', next) else {
            output.push(c);
            continue;
        };
        rest.next();
        output.push(match next {
            'a' => '\u{7}',
            'b' => '\u{8}',
            'f' => '\u{c}',
            'n' => '\n',
            'r' => '\r',
            't' => '\t',
            'v' => '\u{b}',
            other => other,
        });
    }
    output
}

/// `${NAME}` and `${NAME:-default}`, in quotes or not.
fn expand(value: &str, known: &dyn Fn(&str) -> Option<String>) -> String {
    let mut output = String::new();
    let mut rest = value;
    while let Some(at) = rest.find("${") {
        output.push_str(&rest[..at]);
        let body = &rest[at + 2..];
        let found = body.find('}').and_then(|end| {
            let inside = &body[..end];
            match inside.split_once(':') {
                None => Some((end, inside, "")),
                Some((name, default)) => Some((end, name, default.strip_prefix('-')?)),
            }
        });
        if let Some((end, name, default)) = found {
            output.push_str(&known(name).unwrap_or_else(|| default.to_owned()));
            rest = &body[end + 1..];
        } else {
            output.push('$');
            rest = &rest[at + 1..];
        }
    }
    output + rest
}

/// The value as a dotenv file holds it. Compose reads the file too, and takes a `$` as it stands
/// only in single quotes.
fn encode(value: &str) -> Option<String> {
    let plain = value
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"_./:@+,-".contains(&b));
    let double = serde_json::Value::from(value).to_string();
    let single = format!("'{}'", value.replace('\\', "\\\\").replace('\'', "\\'"));
    let forms = if plain {
        [value.to_owned(), double, single]
    } else if value.contains('$') {
        [single, double, value.to_owned()]
    } else {
        [double, single, value.to_owned()]
    };
    forms.into_iter().find(|form| {
        // A quote further on must not become the end of this value.
        let entries = parse(&format!("A={form}\nB=\"'\"\nC='\"'\n"));
        entries.len() == 3 && entries[0].value.as_deref() == Some(value)
    })
}

fn parse(text: &str) -> Vec<Binding> {
    let mut reader = Reader(text);
    let mut entries = Vec::new();
    while !reader.0.is_empty() {
        entries.push(reader.binding());
    }
    entries
}

impl Binding {
    /// The blank lines before it.
    fn gap(&self) -> &str {
        let blanks = self.text.len() - self.text.trim_start_matches(space).len();
        &self.text[..self.text[..blanks].rfind('\n').map_or(0, |at| at + 1)]
    }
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
        Self {
            text: text.to_owned(),
            entries: parse(text),
        }
    }

    pub(super) fn text(&self) -> &str {
        &self.text
    }

    /// Whether the file still holds what was read, so that replacing it loses nobody's change.
    pub(super) fn current(&self, path: &Path) -> bool {
        fs::read_to_string(path).is_ok_and(|text| text == self.text)
    }

    /// By their own names, as Compose tells them apart.
    pub(super) fn values(&self) -> Values {
        self.values_in(&|name| std::env::var(name).ok())
    }

    /// The Bot's own settings, by upper-case name. It takes them in any case; the name as it is
    /// documented counts before another spelling.
    pub(super) fn settings(&self) -> Values {
        let found = self.values();
        let mut settings = Values::default();
        for exact in [false, true] {
            for (name, value) in found.iter() {
                let upper = name.to_ascii_uppercase();
                if (upper == name) == exact {
                    settings.set(&upper, value);
                }
            }
        }
        settings
    }

    /// The last assignment of a key wins. `${NAME}` is an earlier setting of the file, or else a
    /// variable of `process`.
    fn values_in(&self, process: &dyn Fn(&str) -> Option<String>) -> Values {
        let mut values = Values::default();
        let mut earlier: BTreeMap<&str, Option<String>> = BTreeMap::new();
        for entry in &self.entries {
            let Some(key) = &entry.key else { continue };
            let value = entry.value.as_deref().map(|value| {
                expand(value, &|name| match earlier.get(name) {
                    Some(value) => Some(value.clone().unwrap_or_default()),
                    None => process(name),
                })
            });
            match &value {
                Some(value) => values.set(key, value),
                None => values.0.retain(|(known, _)| known != key),
            }
            earlier.insert(key, value);
        }
        values
    }

    /// The first installation's file: every update, without the retired role settings. The `fixed` ones are
    /// decided here, so none of them goes on being made of another setting, which may change with this.
    pub(super) fn merge(&self, updates: &Values, fixed: &[&str]) -> Result<String, Error> {
        self.render(updates, &RETIRED, fixed)
    }

    /// The same file with one setting given a value. Every other entry stays.
    pub(super) fn with(&self, name: &str, value: &str) -> Result<String, Error> {
        let mut updates = Values::default();
        updates.set(name, value);
        self.render(&updates, &[], &[])
    }

    /// An entry whose name differs in case only is another setting, and stays. A file with an open quote
    /// is not edited: nobody knows what its writer meant to be the value.
    fn render(&self, wanted: &Values, dropped: &[&str], fixed: &[&str]) -> Result<String, Error> {
        if self.entries.iter().any(|entry| entry.open) {
            return Err(OPEN.into());
        }
        let current = self.values();
        let made_of_another = |name: &str| {
            let made = |value: &Option<String>| value.as_ref().is_some_and(|v| v.contains("${"));
            let mut entries = self.entries.iter();
            entries.any(|entry| entry.key.as_deref() == Some(name) && made(&entry.value))
        };
        // A line that already says it stays as it is written.
        let updates: Vec<_> = wanted
            .iter()
            .filter(|(name, _)| !among(&RETIRED, name))
            .filter(|update| {
                !current.iter().any(|known| known == *update)
                    || fixed.contains(&update.0) && made_of_another(update.0)
            })
            .collect();
        let line = |name: &str, value: &str| {
            encode(value).ok_or_else(|| format!("{name} 的值无法写入 .env；未做任何修改"))
        };
        let mut written: Vec<&str> = Vec::new();
        let mut output = String::new();
        for entry in &self.entries {
            let name = entry.key.as_deref().unwrap_or_default();
            if among(dropped, name) {
                output.push_str(entry.gap());
                continue;
            }
            let Some((name, value)) = updates.iter().find(|(updated, _)| *updated == name) else {
                output.push_str(&entry.text);
                continue;
            };
            if written.contains(name) {
                output.push_str(entry.gap());
                continue;
            }
            let (prefix, key, tail) = (&entry.prefix, &entry.written, &entry.tail);
            output.push_str(&format!("{prefix}{key}={}{tail}", line(name, value)?));
            written.push(name);
        }
        let mut output = output.trim_end().to_owned();
        let missing: Vec<_> = updates
            .iter()
            .filter(|(name, _)| !written.contains(name))
            .collect();
        if !missing.is_empty() && !output.is_empty() {
            output.push('\n');
        }
        for (name, value) in missing {
            if !output.is_empty() {
                output.push('\n');
            }
            output.push_str(&format!("{name}={}", line(name, value)?));
        }
        output.push('\n');
        self.kept(&output, &updates, dropped)?;
        Ok(output)
    }

    /// Whether the new text reads as intended: an open quote somewhere above may take the lines
    /// written below it, and `${...}` cannot be written as itself.
    fn kept(&self, output: &str, updates: &[(&str, &str)], dropped: &[&str]) -> Result<(), Error> {
        let raw = |entries: &[Binding]| {
            let mut found = BTreeMap::new();
            for entry in entries {
                if let Some(name) = &entry.key
                    && !among(dropped, name)
                    && !updates.iter().any(|(updated, _)| updated == name)
                {
                    found.insert(name.clone(), entry.value.clone());
                }
            }
            found
        };
        let new = Self::new(output);
        let values = new.values();
        let refused = updates
            .iter()
            .find(|update| !values.iter().any(|known| known == **update));
        if let Some((name, _)) = refused {
            return Err(format!("{name} 的值无法写入 .env；未做任何修改").into());
        }
        if raw(&new.entries) != raw(&self.entries) {
            return Err(OPEN.into());
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CASES: &str = include_str!("../../inputs/dotenv-cases.json");

    #[test]
    fn values_decode_quotes_and_leave_comments_out() {
        let values = Document::new(
            "A=plain # note\nexport B=\"two words # kept\"  # note\nC='single'\nD=\"say \\\"x\\\"\"\nE=a#b\n# F=no\ng=low\nA=last\nH=\"\n",
        )
        .settings();
        for (key, value) in [
            ("A", "last"),
            ("B", "two words # kept"),
            ("C", "single"),
            ("D", "say \"x\""),
            ("E", "a#b"),
            ("F", ""),
            ("G", "low"),
            // python-dotenv skips a quote that nothing closes.
            ("H", ""),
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
            Document::new(source).merge(&updates, &[]).unwrap(),
            "# note\nA=\"two words\"  # why\n export B=2\nUNKNOWN='x y'\n\nNEW=9\n"
        );
    }

    #[test]
    fn a_fixed_setting_does_not_change_with_another() {
        let document = Document::new(
            "LLM_MODEL=old\nLLM_BASE_URL=https://a.test/${LLM_MODEL}\nMINE=${LLM_MODEL}!\n",
        );
        let mut values = document.values();
        values.set("LLM_MODEL", "new");
        let new = document.merge(&values, &["LLM_BASE_URL", "LLM_MODEL"]);
        let new = Document::new(&new.unwrap()).values();
        assert_eq!(new.get("LLM_MODEL"), "new");
        assert_eq!(new.get("LLM_BASE_URL"), "https://a.test/old");
        // The person's own line follows, as it is written.
        assert_eq!(new.get("MINE"), "new!");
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
            document.merge(&updates, &[]).unwrap(),
            source
                .replace("A=1\n", "A=2\n")
                .replace("SYSTEM_PROMPT=mine\n", "")
        );
        // Outside the first installation a retired setting is not this program's to remove.
        assert_eq!(document.with("B", "3").unwrap(), format!("{source}\nB=3\n"));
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
            document.merge(&values, &[]).unwrap(),
            "# operator notes\nCUSTOM_EXTENSION=keep\n\nSOUL_FILE=character/SOUL.md\n"
        );
    }

    /// The same table as in yuki-core, which has its own copy of this parser.
    fn cases(kind: &str) -> Vec<serde_json::Value> {
        let table: serde_json::Value = serde_json::from_str(CASES).unwrap();
        table[kind].as_array().unwrap().clone()
    }

    #[test]
    fn the_documented_spelling_of_a_setting_counts_before_another() {
        let document = Document::new("LLM_MODEL=ours\nllm_model=other\nllm_api_key=key\n");
        let settings = document.settings();
        assert_eq!(settings.get("LLM_MODEL"), "ours");
        assert_eq!(settings.get("LLM_API_KEY"), "key");
        assert_eq!(document.values().get("LLM_API_KEY"), "");
    }

    /// What python-dotenv 1.2.2's `dotenv_values` gives for the same text, name by name.
    #[test]
    fn a_file_reads_as_python_dotenv_reads_it() {
        let process = |name: &str| (name == "OUTSIDE").then(|| "process".to_owned());
        for case in cases("reads") {
            let values = Document::new(case[0].as_str().unwrap()).values_in(&process);
            let found: Vec<_> = values.iter().collect();
            assert_eq!(serde_json::json!(found), case[1], "{}", case[0]);
        }
    }

    #[test]
    fn an_edit_finds_the_setting_that_reading_finds() {
        for case in cases("edits") {
            let new = Document::new(case[0].as_str().unwrap()).with("A", "9");
            let new = new.unwrap();
            assert_eq!(new, case[1].as_str().unwrap(), "{}", case[0]);
            assert_eq!(Document::new(&new).values().get("A"), "9");
        }
    }

    #[test]
    fn a_written_value_reads_back_or_is_refused() {
        for value in cases("writes") {
            let value = value.as_str().unwrap();
            let new = Document::new("Z='z'\n").with("A", value).unwrap();
            let values = Document::new(&new).values();
            assert_eq!((values.get("A"), values.get("Z")), (value, "z"), "{new}");
        }
        assert_eq!(encode("a$b").unwrap(), "'a$b'");
        let error = Document::new("")
            .with("A", "private${X}word")
            .err()
            .unwrap();
        assert!(error.to_string().starts_with("A ") && !error.to_string().contains("private"));
        for text in cases("open") {
            let refused = Document::new(text.as_str().unwrap()).with("A", "two words");
            assert_eq!(refused.err().unwrap().to_string(), OPEN, "{text}");
        }
    }
}
