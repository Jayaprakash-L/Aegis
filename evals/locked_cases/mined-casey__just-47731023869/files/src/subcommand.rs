use {super::*, clap_mangen::Man};

pub const INIT_JUSTFILE: &str = "\
# https://just.systems

default:
    echo 'Hello, world!'
";

static BACKTICK_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new("(`.*?`)|(`[^`]*$)").unwrap());

const CHOOSER_CANCELLED_EXIT_STATUS: i32 = 130;

#[derive(PartialEq, Clone, Debug, IntoStaticStr)]
#[strum(serialize_all = "kebab-case")]
pub(crate) enum Subcommand {
  Changelog,
  Choose {
    chooser: Option<Utf8PathBuf>,
  },
  Clean {
    path: Option<Modulepath>,
  },
  Command {
    arguments: Vec<String>,
    binary: String,
  },
  Completions {
    shell: Shell,
  },
  Dump {
    format: DumpFormat,
  },
  Edit,
  Evaluate {
    format: EvaluateFormat,
    path: Modulepath,
  },
  Format,
  FormatFiles {
    files: Vec<Utf8PathBuf>,
  },
  Groups,
  Init,
  List {
    path: Modulepath,
  },
  Man,
  Request {
    request: Request,
  },
  Run {
    arguments: Vec<String>,
  },
  Show {
    path: Modulepath,
  },
  Summary,
  Usage {
    path: Modulepath,
  },
  Variables,
}

impl Default for Subcommand {
  fn default() -> Self {
    Self::Run {
      arguments: Vec::new(),
    }
  }
}

impl Subcommand {
  pub(crate) fn execute<'src>(&self, config: &Config, loader: &'src Loader) -> RunResult<'src> {
    use Subcommand::*;

    match self {
      Changelog => return Self::changelog(),
      Completions { shell } => return Self::completions(*shell),
      FormatFiles { files } => return Self::format_files(config, files, loader),
      Init => return Self::init(config),
      Man => return Self::man(),
      Request { request } => return Self::request(request),
      _ => {}
    }

    let search = Search::search(config)?;

    if matches!(self, Edit) {
      return Self::edit(&search);
    }

    if matches!(self, Format) {
      return Self::format_file(config, &search.justfile, loader, search.tempdir.is_some());
    }

    let compilation = Self::compile(config, loader, &search)?;
    let justfile = &compilation.justfile;

    match self {
      Choose { chooser } => Self::choose(
        chooser.as_deref(),
        config,
        justfile,
        &compilation.overrides,
        &search,
      ),
      Command { .. } | Evaluate { .. } => {
        justfile.run(config, &search, &[], &compilation.overrides)
      }
      Clean { path } => Self::clean(config, &search, path.as_ref()),
      Dump { format } => Self::dump(config, compilation, *format),
      Groups => Self::groups(config, justfile),
      List { path } => Self::list(config, justfile, path),
      Run { arguments } => Self::run(config, loader, search, compilation, arguments),
      Show { path } => Self::show(config, justfile, path),
      Summary => Self::summary(config, justfile),
      Usage { path } => Self::usage(config, justfile, path),
      Variables => Self::variables(justfile),
      Changelog
      | Completions { .. }
      | Edit
      | Format
      | FormatFiles { .. }
      | Init
      | Man
      | Request { .. } => {
        unreachable!()
      }
    }
  }

  fn groups(config: &Config, justfile: &Justfile) -> RunResult<'static> {
    println!("Recipe groups:");
    for group in justfile.public_groups(config) {
      println!("{}{group}", config.list_prefix);
    }
    Ok(())
  }

  pub(crate) fn name(&self) -> &'static str {
    self.into()
  }

  fn help_module(justfile: &Justfile, arguments: &[String]) -> Option<Modulepath> {
    let (last, path) = arguments.split_last()?;

    if last != "--help" && last != "-h" {
      return None;
    }

    let path = Modulepath::try_from(
      path
        .iter()
        .map(String::as_str)
        .collect::<Vec<&str>>()
        .as_slice(),
    )
    .ok()?;

    justfile.submodule(&path)?;

    Some(path)
  }

  fn default_list_module(
    config: &Config,
    justfile: &Justfile,
    arguments: &[String],
  ) -> Option<Modulepath> {
    let path = if arguments.is_empty() {
      Modulepath::default()
    } else if arguments[0].contains(':') {
      if arguments.len