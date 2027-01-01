//! The questions of the guided setup, in upstream's words: marks, optional colour, `:back` and `:quit`.
use crate::Error;
use std::io::{self, IsTerminal, Read, Write};

/// Why a question, a page or the whole setup ends without its answer.
#[derive(Debug, PartialEq)]
pub(super) enum Stop {
    Back,
    Quit,
    /// The answers so far do not hold; the page is asked again.
    Invalid(String),
    /// Nothing more can be asked.
    Failed(String),
}

impl From<Error> for Stop {
    fn from(error: Error) -> Self {
        Self::Invalid(error.to_string())
    }
}

impl From<String> for Stop {
    fn from(error: String) -> Self {
        Self::Invalid(error)
    }
}

impl From<&str> for Stop {
    fn from(error: &str) -> Self {
        Self::Invalid(error.to_owned())
    }
}

/// Where answers come from. `None` is the end of the input, or Ctrl-C.
pub(super) trait Keyboard {
    fn line(&mut self, prompt: &str, secret: bool) -> io::Result<Option<String>>;
}

const INTERRUPT: u8 = 3;
const LONGEST: usize = 1 << 16;

fn read_line(input: &mut dyn Read) -> io::Result<Option<String>> {
    let mut line = Vec::new();
    let mut byte = [0];
    loop {
        match input.read(&mut byte) {
            Ok(0) if line.is_empty() => return Ok(None),
            Ok(0) => break,
            Ok(_) if byte[0] == INTERRUPT => return Ok(None),
            Ok(_) if byte[0] == b'\n' => break,
            Ok(_) if line.len() < LONGEST => line.push(byte[0]),
            Ok(_) => return Err(io::Error::other("输入过长")),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
    String::from_utf8(line)
        .map(Some)
        .map_err(|_| io::Error::other("输入不是 UTF-8 文本"))
}

/// Standard input, for every answer: a secret taken from anywhere else would leave its own line behind as the
/// answer to the next question. A terminal does not show a secret while it is typed.
pub(super) struct Console;

#[cfg(unix)]
mod mode {
    use super::INTERRUPT;
    use rustix::termios::{
        LocalModes, OptionalActions, SpecialCodeIndex, Termios, tcgetattr, tcsetattr,
    };
    use std::{io, os::fd::BorrowedFd};

    /// Around a secret whatever else was typed or pasted goes, as with upstream's getpass: it may be the rest of
    /// it.
    fn when(secret: bool) -> OptionalActions {
        if secret {
            OptionalActions::Flush
        } else {
            OptionalActions::Drain
        }
    }

    /// How a terminal takes one answer. Ctrl-C ends the line instead of this program, so that the mode it had
    /// before always comes back.
    pub(super) struct Mode<'a> {
        terminal: BorrowedFd<'a>,
        before: Option<Termios>,
        secret: bool,
    }

    impl<'a> Mode<'a> {
        pub(super) fn new(terminal: BorrowedFd<'a>, secret: bool) -> io::Result<Self> {
            let before = tcgetattr(terminal)?;
            let mut asked = before.clone();
            asked.local_modes.remove(LocalModes::ISIG);
            asked.special_codes[SpecialCodeIndex::VEOL] = INTERRUPT;
            if secret {
                asked.local_modes.remove(LocalModes::ECHO);
            }
            tcsetattr(terminal, when(secret), &asked)?;
            Ok(Self {
                terminal,
                before: Some(before),
                secret,
            })
        }

        pub(super) fn end(mut self) -> io::Result<()> {
            self.restore()
        }

        fn restore(&mut self) -> io::Result<()> {
            if let Some(before) = &self.before {
                tcsetattr(self.terminal, when(self.secret), before)?;
            }
            self.before = None;
            Ok(())
        }
    }

    impl Drop for Mode<'_> {
        fn drop(&mut self) {
            let _ = self.restore();
        }
    }
}

fn show(prompt: &str) -> io::Result<()> {
    let mut output = io::stdout().lock();
    output.write_all(prompt.as_bytes())?;
    output.flush()
}

#[cfg(unix)]
impl Keyboard for Console {
    fn line(&mut self, prompt: &str, secret: bool) -> io::Result<Option<String>> {
        use std::os::fd::AsFd;
        let input = io::stdin();
        let typed = input.is_terminal();
        let mode = typed
            .then(|| mode::Mode::new(input.as_fd(), secret))
            .transpose()?;
        show(prompt)?;
        let answer = read_line(&mut input.lock());
        if let Some(mode) = mode {
            mode.end()?;
        }
        if secret && typed {
            show("\n")?;
        }
        answer
    }
}

#[cfg(not(unix))]
impl Keyboard for Console {
    fn line(&mut self, prompt: &str, secret: bool) -> io::Result<Option<String>> {
        let input = io::stdin();
        if secret && input.is_terminal() {
            return Err(io::Error::other(
                "这里不能隐藏输入的凭据；请在部署镜像里运行向导",
            ));
        }
        show(prompt)?;
        read_line(&mut input.lock())
    }
}

pub(super) struct Terminal<'a> {
    color: bool,
    keyboard: &'a mut dyn Keyboard,
    output: &'a mut dyn Write,
}

/// Whether to use colour on standard output.
pub(super) fn colored(no_color: bool) -> bool {
    let named = |name: &str| std::env::var(name).unwrap_or_default();
    !no_color
        && io::stdout().is_terminal()
        && std::env::var_os("NO_COLOR").is_none()
        && !named("TERM").eq_ignore_ascii_case("dumb")
        && named("CI").is_empty()
}

impl<'a> Terminal<'a> {
    pub(super) fn new(
        color: bool,
        keyboard: &'a mut dyn Keyboard,
        output: &'a mut dyn Write,
    ) -> Self {
        Self {
            color,
            keyboard,
            output,
        }
    }

    /// A terminal that is gone also ends the input, and that ends the setup.
    pub(super) fn line(&mut self, text: &str) {
        let _ = writeln!(self.output, "{text}");
        let _ = self.output.flush();
    }

    fn painted(&mut self, text: &str, color: u8) {
        if self.color {
            self.line(&format!("\x1b[{color}m{text}\x1b[0m"));
        } else {
            self.line(text);
        }
    }

    pub(super) fn title(&mut self, text: &str) {
        self.painted(text, 36);
    }

    pub(super) fn step(&mut self, current: usize, total: usize, text: &str) {
        self.painted(&format!("[{current}/{total}] {text}"), 36);
    }

    pub(super) fn info(&mut self, text: &str) {
        self.painted(&format!("i {text}"), 34);
    }

    pub(super) fn success(&mut self, text: &str) {
        self.painted(&format!("✓ {text}"), 32);
    }

    pub(super) fn warning(&mut self, text: &str) {
        self.painted(&format!("! {text}"), 33);
    }

    pub(super) fn error(&mut self, text: &str) {
        self.painted(&format!("× {text}"), 31);
    }

    pub(super) fn disabled(&mut self, text: &str) {
        self.painted(&format!("○ {text}"), 90);
    }

    pub(super) fn navigation_hint(&mut self) {
        self.disabled("输入 :back 返回上一页，输入 :quit 安全退出（必须输入开头的英文冒号“:”）");
    }

    fn read(&mut self, prompt: &str, secret: bool) -> Result<String, Stop> {
        let answer = self
            .keyboard
            .line(prompt, secret)
            .map_err(|error| Stop::Failed(format!("无法读取输入：{error}")))?
            .ok_or(Stop::Quit)?;
        let answer = answer.trim();
        match answer.to_lowercase().as_str() {
            ":back" => Err(Stop::Back),
            ":quit" => Err(Stop::Quit),
            _ => Ok(answer.to_owned()),
        }
    }

    /// An answer that must be there; empty takes the default.
    pub(super) fn ask(&mut self, label: &str, default: &str) -> Result<String, Stop> {
        let prompt = if default.is_empty() {
            format!("{label}: ")
        } else {
            format!("{label} [{default}]: ")
        };
        loop {
            let answer = self.read(&prompt, false)?;
            if !answer.is_empty() {
                return Ok(answer);
            }
            if !default.is_empty() {
                return Ok(default.to_owned());
            }
            self.error(&format!("{label}不能为空"));
        }
    }

    pub(super) fn ask_secret(&mut self, label: &str, configured: bool) -> Result<String, Stop> {
        let kept = if configured {
            "（留空保留现有值）"
        } else {
            ""
        };
        self.read(&format!("{label}{kept}: "), true)
    }

    pub(super) fn confirm(&mut self, label: &str, default: bool) -> Result<bool, Stop> {
        let choices = if default { "[Y/n]" } else { "[y/N]" };
        loop {
            match self
                .read(&format!("{label} {choices}: "), false)?
                .to_lowercase()
                .as_str()
            {
                "" => return Ok(default),
                "y" | "yes" | "是" => return Ok(true),
                "n" | "no" | "否" => return Ok(false),
                _ => self.error("请输入 y 或 n"),
            }
        }
    }

    /// One of the choices, each a value and its description, by number or by value. The answer is its place.
    pub(super) fn choose(
        &mut self,
        label: &str,
        choices: &[(&str, &str)],
        default: &str,
    ) -> Result<usize, Stop> {
        self.line(label);
        for (index, (value, description)) in choices.iter().enumerate() {
            let mark = if *value == default { "*" } else { " " };
            self.line(&format!("  {}. [{mark}] {description}", index + 1));
        }
        loop {
            let answer = self.read(&format!("请选择 [{default}]: "), false)?;
            let wanted = if answer.is_empty() {
                default
            } else {
                answer.as_str()
            };
            let found = choices.iter().enumerate().position(|(index, (value, _))| {
                *value == wanted || (index + 1).to_string() == wanted
            });
            if let Some(found) = found {
                return Ok(found);
            }
            self.error("选择无效");
        }
    }

    /// Any of the choices, each a value and its description, or none. The answers are their places, in the order
    /// they were given in.
    pub(super) fn choose_many(
        &mut self,
        label: &str,
        choices: &[(&str, &str)],
    ) -> Result<Vec<usize>, Stop> {
        self.line(label);
        for (index, (_, description)) in choices.iter().enumerate() {
            self.line(&format!("  {}. {description}", index + 1));
        }
        self.line("  a. 全部区块");
        loop {
            let answer = self.read("请选择编号（逗号分隔，留空不修改）: ", false)?;
            if answer.is_empty() {
                return Ok(Vec::new());
            }
            if ["a", "all", "全部"].contains(&answer.to_lowercase().as_str()) {
                return Ok((0..choices.len()).collect());
            }
            let named = |wanted: &str| {
                choices.iter().enumerate().position(|(index, (value, _))| {
                    *value == wanted || (index + 1).to_string() == wanted
                })
            };
            let typed = answer.split(',').map(str::trim);
            let found: Option<Vec<usize>> =
                typed.filter(|item| !item.is_empty()).map(named).collect();
            if let Some(mut found) = found.filter(|found| !found.is_empty()) {
                let mut seen = Vec::new();
                found.retain(|place| {
                    let new = !seen.contains(place);
                    seen.push(*place);
                    new
                });
                return Ok(found);
            }
            self.error("选择无效，请输入页面中显示的编号");
        }
    }
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;
    use std::collections::VecDeque;

    /// Prepared answers, and the questions they were given to. A secret is taken from `secrets`, by a word of
    /// its question.
    #[derive(Default)]
    pub(in super::super) struct Script {
        pub(in super::super) answers: VecDeque<&'static str>,
        pub(in super::super) secrets: Vec<(&'static str, &'static str)>,
        pub(in super::super) prompts: Vec<String>,
    }

    impl Keyboard for Script {
        fn line(&mut self, prompt: &str, secret: bool) -> io::Result<Option<String>> {
            self.prompts.push(prompt.to_owned());
            if secret {
                let named = self.secrets.iter().find(|(word, _)| prompt.contains(word));
                return Ok(Some(
                    named.map_or("test-api-key", |(_, value)| *value).to_owned(),
                ));
            }
            Ok(self.answers.pop_front().map(str::to_owned))
        }
    }

    fn asked<T>(
        answers: &[&'static str],
        ask: impl FnOnce(&mut Terminal) -> Result<T, Stop>,
    ) -> (Result<T, Stop>, Vec<String>, String) {
        let mut script = Script {
            answers: answers.iter().copied().collect(),
            ..Script::default()
        };
        let mut output = Vec::new();
        let result = ask(&mut Terminal::new(false, &mut script, &mut output));
        (result, script.prompts, String::from_utf8(output).unwrap())
    }

    #[test]
    fn an_answer_is_a_value_a_default_or_a_way_out() {
        let (answer, prompts, output) = asked(&["", " x "], |ui| ui.ask("名称", ""));
        assert_eq!(answer, Ok("x".into()));
        assert_eq!(prompts, ["名称: ", "名称: "]);
        assert_eq!(output, "× 名称不能为空\n");
        let (answer, prompts, _) = asked(&[""], |ui| ui.ask("名称", "旧"));
        assert_eq!(
            (answer, prompts),
            (Ok("旧".into()), vec!["名称 [旧]: ".into()])
        );
        for (typed, stop) in [(vec![":BACK"], Stop::Back), (vec![":quit"], Stop::Quit)] {
            assert_eq!(asked(&typed, |ui| ui.ask("名称", "旧")).0, Err(stop));
        }
        assert_eq!(asked(&[], |ui| ui.confirm("写？", true)).0, Err(Stop::Quit));
        let (answer, prompts, output) = asked(&["maybe", "是"], |ui| ui.confirm("写？", false));
        assert_eq!(answer, Ok(true));
        assert_eq!(prompts[0], "写？ [y/N]: ");
        assert_eq!(output, "× 请输入 y 或 n\n");
    }

    #[test]
    fn a_choice_is_taken_by_number_by_name_or_by_default() {
        let choices = [("off", "关闭"), ("on", "开启")];
        for (typed, wanted) in [("1", 0), ("on", 1), ("", 1)] {
            let (answer, _, output) =
                asked(&["tavily", typed], |ui| ui.choose("方式", &choices, "on"));
            assert_eq!(answer, Ok(wanted), "{typed}");
            assert_eq!(output, "方式\n  1. [ ] 关闭\n  2. [*] 开启\n× 选择无效\n");
        }
    }

    #[test]
    fn several_choices_are_taken_once_each_and_an_empty_answer_takes_none() {
        let choices = [("web", "Web"), ("vision", "Vision"), ("plugin", "Plugin")];
        for (typed, wanted) in [
            ("", vec![]),
            ("ALL", vec![0, 1, 2]),
            ("3, web,1,", vec![2, 0]),
        ] {
            let (answer, prompts, output) = asked(&["1,9", ",", typed], |ui| {
                ui.choose_many("区块：", &choices)
            });
            assert_eq!(answer, Ok(wanted), "{typed}");
            assert_eq!(prompts[0], "请选择编号（逗号分隔，留空不修改）: ");
            assert!(
                output.starts_with("区块：\n  1. Web\n  2. Vision\n  3. Plugin\n  a. 全部区块\n")
            );
            assert_eq!(output.matches("× 选择无效").count(), 2);
        }
    }

    #[test]
    fn a_line_ends_with_its_end_the_input_or_ctrl_c() {
        let read = |mut text: &[u8]| read_line(&mut text).unwrap();
        assert_eq!(read(b"a\nb\n"), Some("a".into()));
        assert_eq!(read(b"last"), Some("last".into()));
        assert_eq!(read(b""), None);
        assert_eq!(read(b"half\x03"), None);
    }
}
