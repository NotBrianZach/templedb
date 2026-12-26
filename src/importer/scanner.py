#!/usr/bin/env python3
"""
File scanner and type detector for project import
"""
import os
import re
import subprocess
from pathlib import Path
from typing import List, Tuple, Optional, Dict, Set
from dataclasses import dataclass


# File extensions that identify binary assets (skip text-based analysis for these)
BINARY_ASSET_TYPES = {
    'image_svg', 'image_png', 'image_jpg', 'image_gif', 'image_webp', 'image_ico',
    'font', 'pdf', 'wasm', 'audio', 'video', 'archive', 'binary_asset',
    'binary_encrypted',
}

# File type patterns (order matters - more specific patterns first)
FILE_TYPE_PATTERNS = [
    # Binary assets (SVG is technically text/xml but treat uniformly with other assets)
    (r'\.svg$', 'image_svg', None),
    (r'\.png$', 'image_png', None),
    (r'\.jpe?g$', 'image_jpg', None),
    (r'\.gif$', 'image_gif', None),
    (r'\.webp$', 'image_webp', None),
    (r'\.ico$', 'image_ico', None),
    (r'\.(woff2?|ttf|otf|eot)$', 'font', None),
    (r'\.pdf$', 'pdf', None),
    (r'\.wasm$', 'wasm', None),
    (r'\.gpg$', 'binary_encrypted', None),
    (r'\.asc$', 'text_asc', None),
    (r'\.(mp3|wav|ogg|flac)$', 'audio', None),
    (r'\.(mp4|webm|mov|mkv)$', 'video', None),
    (r'\.(zip|tar|tar\.gz|tgz|tar\.bz2|7z)$', 'archive', None),

    # SQL files
    (r'schema\.sql$', 'sql_schema', None),
    (r'\.sql$', 'sql_migration', lambda p: 'migration' in p.lower()),
    (r'\.sql$', 'sql_file', None),  # Catch all SQL files

    # React/Component files
    (r'\.jsx$', 'jsx_component', None),
    (r'\.tsx$', 'tsx_component', None),

    # TypeScript/JavaScript
    (r'\.test\.(ts|js)$', 'test_file', None),
    (r'\.spec\.(ts|js)$', 'spec_file', None),
    (r'\.ts$', 'typescript', lambda p: 'supabase/functions' not in p),
    (r'supabase/functions/.*\.(ts|js)$', 'edge_function', None),
    (r'jest\.config\.js$', 'jest_config', None),
    (r'webpack\.config\.js$', 'webpack_config', None),
    (r'vite\.config\.js$', 'vite_config', None),
    (r'rollup\.config\.js$', 'rollup_config', None),
    (r'\.cjs$', 'javascript', None),
    (r'\.mjs$', 'javascript', None),
    (r'\.js$', 'javascript', None),

    # Shell configurations
    (r'\.bashrc$', 'bash_config', None),
    (r'\.bash_profile$', 'bash_profile', None),
    (r'\.zshrc$', 'zsh_config', None),
    (r'\.profile$', 'shell_profile', None),
    (r'\.fish$', 'fish_config', None),
    (r'\.aliases$', 'shell_aliases', None),

    # Git configurations
    (r'\.gitignore$', 'git_ignore', None),
    (r'\.gitattributes$', 'git_attributes', None),
    (r'\.gitmodules$', 'git_modules', None),
    (r'\.gitconfig$', 'git_config', None),

    # Editor configurations
    (r'\.editorconfig$', 'editor_config', None),
    (r'\.prettierrc', 'prettier_config', None),
    (r'\.eslintrc', 'eslint_config', None),
    (r'\.vimrc$', 'vim_config', None),
    (r'init\.vim$', 'nvim_config', None),
    (r'\.rubocop\.ya?ml$', 'rubocop', None),
    (r'\.stylelintrc', 'stylelint', None),
    (r'\.flake8$', 'flake8_config', None),
    (r'\.babelrc', 'babel_config', None),
    (r'\.browserslistrc$', 'browserslist', None),
    (r'settings\.json$', 'vscode_settings', lambda p: '.vscode' in p),

    # Emacs Lisp
    (r'\.spacemacs$', 'emacs_config', None),
    (r'\.el$', 'emacs_lisp', None),

    # Version managers
    (r'\.nvmrc$', 'nvm_rc', None),
    (r'\.ruby-version$', 'ruby_version', None),
    (r'\.python-version$', 'python_version', None),
    (r'\.node-version$', 'node_version', None),

    # CI/CD configurations
    (r'\.travis\.ya?ml$', 'travis_ci', None),
    (r'\.gitlab-ci\.ya?ml$', 'gitlab_ci', None),
    (r'\.github/workflows/.*\.ya?ml$', 'github_workflow', None),
    (r'\.circleci/config\.ya?ml$', 'circleci_config', None),
    (r'Jenkinsfile$', 'jenkins_file', None),
    (r'dependabot\.ya?ml$', 'dependabot', None),

    # Programming languages
    (r'\.rs$', 'rust', None),
    (r'\.go$', 'go', None),
    (r'\.rb$', 'ruby', None),
    (r'\.java$', 'java', None),
    (r'\.kt$', 'kotlin', None),
    (r'\.swift$', 'swift', None),
    (r'\.c$', 'c', None),
    (r'\.cpp$', 'cpp', None),
    (r'\.cs$', 'csharp', None),
    (r'\.php$', 'php', None),
    (r'\.scala$', 'scala', None),
    (r'\.clj$', 'clojure', None),
    (r'\.ex$', 'elixir', None),
    (r'\.erl$', 'erlang', None),
    (r'\.hs$', 'haskell', None),
    (r'\.lua$', 'lua', None),
    # `.pl` is ambiguous between Perl and Prolog. templedb's own six are
    # Prolog — src/services/*_logic.pl, SWI-Prolog rule sets that are the
    # source of truth for deploy/env/nixos/test/merge/graph decisions — so
    # the naming convention discriminates before the Perl fallback.
    # Classification is path-only by design here, so a content sniff for
    # `:- ` is not available.
    (r'_logic\.pl$', 'prolog_source', None),
    (r'\.(pro|plt)$', 'prolog_source', None),
    (r'\.pl$', 'perl', None),
    (r'\.r$', 'r', None),

    # Package managers and dependencies
    (r'requirements\.txt$', 'pip_requirements', None),
    (r'Pipfile$', 'pipfile', None),
    (r'pyproject\.toml$', 'poetry_config', None),
    (r'setup\.py$', 'setup_py', None),
    (r'Cargo\.toml$', 'cargo_toml', None),
    (r'Cargo\.lock$', 'cargo_lock', None),
    (r'Gemfile$', 'gemfile', None),
    (r'Gemfile\.lock$', 'gemfile_lock', None),
    (r'go\.mod$', 'go_mod', None),
    (r'go\.sum$', 'go_sum', None),
    (r'flake\.lock$', 'nix_flake_lock', None),
    (r'package-lock\.json$', 'npm_lock', None),
    (r'pnpm-lock\.yaml$', 'pnpm_lock', None),
    (r'yarn\.lock$', 'yarn_lock', None),
    (r'\.lock$', 'lock_file', None),
    (r'composer\.json$', 'composer_json', None),
    (r'\.npmrc$', 'npm_rc', None),
    (r'\.yarnrc$', 'yarn_rc', None),
    (r'package\.json$', 'package_json', None),

    # Build tools
    (r'Makefile$', 'makefile', None),
    (r'Rakefile$', 'rakefile', None),
    (r'build\.gradle$', 'gradle_build', None),
    (r'pom\.xml$', 'maven_pom', None),
    (r'CMakeLists\.txt$', 'cmake', None),
    (r'tsconfig\.json$', 'tsconfig', None),

    # Infrastructure as Code
    (r'\.tf$', 'terraform', None),
    (r'\.tfvars$', 'terraform_vars', None),
    (r'playbook\.ya?ml$', 'ansible_playbook', None),
    (r'inventory\.ya?ml$', 'ansible_inventory', None),
    (r'k8s\.ya?ml$', 'kubernetes', None),
    (r'Chart\.ya?ml$', 'helm_chart', None),

    # Database
    (r'schema\.prisma$', 'prisma_schema', None),

    # Testing
    (r'pytest\.ini$', 'pytest_config', None),

    # Styles
    (r'\.css$', 'css', None),
    (r'\.scss$', 'scss', None),
    (r'\.html$', 'html', None),
    (r'\.htm$', 'html', None),
    # Server-side includes. Same content as .html as far as this table is
    # concerned, and load-bearing: woofspetsalon.com is five pages that
    # each `<!--#include file="/header.shtml">` three partials, and those
    # four files were the only ones a commit of the site refused, so the
    # tracked copy would have rendered every page with no header and no
    # navbar. A name this table has never heard of is silently left out
    # of the commit, which is the worst place to learn a new extension.
    (r'\.shtml$', 'html', None),
    (r'\.shtm$', 'html', None),
    # The partial's own template is the same content type. Deliberately
    # specific rather than a generic `\.template$` rule: that would also
    # claim nginx.conf.template and friends and call them HTML.
    (r'\.shtml\.template$', 'html', None),

    # Docker
    (r'Dockerfile$', 'docker_file', None),
    (r'docker-compose\.ya?ml$', 'docker_compose', None),

    # Nix
    (r'flake\.nix$', 'nix_flake', None),
    (r'shell\.nix$', 'nix_shell', None),
    (r'default\.nix$', 'nix_default', None),
    (r'\.nix$', 'nix_file', None),

    # Platform-specific
    (r'Procfile$', 'procfile', None),
    (r'vercel\.json$', 'vercel_config', None),
    (r'netlify\.toml$', 'netlify_config', None),
    (r'railway\.json$', 'railway_config', None),

    # Configuration
    (r'\.env', 'env_file', None),

    # Deployment files
    (r'\.service$', 'systemd_service', None),
    (r'ecosystem\.config\.js$', 'pm2_config', None),
    (r'deploy\.sh$', 'deployment_script', None),
    (r'deploy\.py$', 'deployment_script', None),
    (r'templedb-deploy\.sh$', 'deployment_script', None),
    (r'deployment.*\.ya?ml$', 'deployment_config', None),

    # Task runners and extensionless build files. `Makefile` and `Dockerfile`
    # were always here; these are the ones that were not, and an unmatched
    # name is dropped silently — see `scan_directory`.
    (r'(^|/)[Jj]ustfile$', 'justfile', None),
    (r'(^|/)Taskfile\.ya?ml$', 'taskfile', None),
    (r'(^|/)Caddyfile$', 'caddyfile', None),
    (r'(^|/)Vagrantfile$', 'vagrantfile', None),
    (r'(^|/)Brewfile$', 'brewfile', None),
    (r'(^|/)CODEOWNERS$', 'codeowners', None),
    (r'(^|/)Dockerfile\.', 'docker_file', None),   # Dockerfile.dev, .prod, …
    (r'(^|/)\.dockerignore$', 'docker_ignore', None),
    (r'\.mk$', 'makefile', None),

    # Documentation
    (r'README$', 'readme', lambda p: p.upper() == 'README'),
    (r'README\.md', 'markdown', None),
    (r'CHANGELOG\.md$', 'changelog', None),
    (r'LICENSE', 'license', None),                 # LICENSE, LICENSE.txt, …
    (r'CONTRIBUTING\.md$', 'contributing', None),
    (r'SECURITY\.md$', 'security_policy', None),

    # Misc
    (r'robots\.txt$', 'robots_txt', None),
    (r'\.htaccess$', 'htaccess', None),

    # Generic configs (catch-all - must be last)
    (r'\.ya?ml$', 'config_yaml', None),
    (r'\.jsonc$', 'config_json', None),
    (r'\.json$', 'config_json', None),
    # Web app manifests. Unclassified, a tracked one read as deleted on every
    # scan of a workspace, which has no git index to fall back on.
    (r'\.webmanifest$', 'config_json', None),
    (r'\.toml$', 'config_toml', None),
    (r'\.(ini|cfg|conf|properties)$', 'config_file', None),

    # Interface definitions
    (r'\.proto$', 'protobuf', None),
    (r'\.graphql$', 'graphql', None),
    (r'\.xml$', 'xml', None),

    # Scripts
    (r'\.sh$', 'shell_script', None),
    (r'\.(bash|zsh)$', 'shell_script', None),
    (r'\.ps1$', 'powershell', None),
    (r'\.(bat|cmd)$', 'batch_script', None),
    (r'\.py$', 'python', None),
    (r'\.exs?$', 'elixir', None),
    (r'\.jl$', 'julia', None),
    (r'\.zig$', 'zig', None),

    # Documentation and plain text (catch-all)
    (r'\.md$', 'markdown', None),
    (r'\.(rst|adoc|org)$', 'document', None),
    (r'\.tex$', 'latex', None),
    (r'\.(patch|diff)$', 'patch', None),
    (r'\.csv$', 'csv', None),
    (r'\.te?xt$', 'text_file', None),
]

# Reached only for a path the project's own authority already claims. See
# `scan_directory`: `get_file_type` returning None means "I don't recognise
# this", which is not the same as "this isn't part of the project", and
# conflating the two is how a `justfile` disappeared from a commit that
# reported success with two files.
GENERIC_TEXT_TYPE = 'text_file'
GENERIC_BINARY_TYPE = 'binary_asset'


def classify_path(rel_path: str) -> Optional[str]:
    """Return the file type for a project-relative path, or None if unknown.

    The single classifier. `commit.py` used to carry a second, much smaller
    extension map of its own and fall back to `file_types LIMIT 1` for
    anything it missed, which is why every `.rs` file in templedb-rust is
    recorded as `api_route`.
    """
    for pattern, type_name, test_func in FILE_TYPE_PATTERNS:
        if re.search(pattern, rel_path):
            if test_func and not test_func(rel_path):
                continue
            return type_name
    return None

# Individual files to skip, by path pattern. Policy, not accident: these
# are named here deliberately, the way SKIP_DIRS names node_modules, so
# they are skipped silently rather than reported as unrecognised.
#
# `<name>.tmp.<pid>[.<suffix>]` is atomic-write debris — write to a temp
# path, then `os.replace` onto the target, which leaves nothing behind on
# success. A surviving temp file therefore means a writer died mid-write,
# and 67 of them had been scanned into project_files with current content
# (55 in math-academy-scraper, 9 in frontend, 3 in system_config), where
# they also materialise into every workspace those projects produce.
# templedb writes this shape itself in cli/commands/file.py.
SKIP_FILE_PATTERNS = [
    r'\.tmp\.\d+(\.[0-9a-f]+)?$',   # foo.ts.tmp.241132.1784033891676
    r'(^|/)\.#',                    # Emacs lock symlinks
    r'~$',                          # editor backups
    r'(^|/)\.DS_Store$',
    r'\.orig$', r'\.rej$',          # merge/patch debris
]


def is_ignored_path(rel_path: str) -> bool:
    """True for paths SKIP_FILE_PATTERNS declares out of scope."""
    return any(re.search(p, rel_path) for p in SKIP_FILE_PATTERNS)


# Directories to skip during scanning
SKIP_DIRS = {
    'node_modules', '.git', 'venv', '__pycache__',
    'dist', 'build', '.direnv', '.next', '.open-next', '.wrangler', 'target',
    '.pytest_cache', 'coverage', '.venv', 'env',
    'bzaenv', 'library', 'usrlib'  # Project-specific build artifacts
}


@dataclass
class ScannedFile:
    """Represents a scanned file"""
    absolute_path: str
    relative_path: str
    file_name: str
    file_type: str
    component_name: Optional[str] = None
    lines_of_code: int = 0


class FileScanner:
    """Scans project directories and detects file types"""

    def __init__(self, project_root: str):
        self.project_root = Path(project_root).resolve()
        self._git_files: Optional[Set[str]] = self._load_git_files()
        # Project-relative paths the last scan refused to return.
        self.skipped_files: List[str] = []

    def _load_git_files(self) -> Optional[Set[str]]:
        """
        Get the set of files git would include (tracked + untracked but not ignored).
        Returns None if not a git repo or git unavailable.
        """
        if not (self.project_root / '.git').exists():
            return None
        try:
            result = subprocess.run(
                ['git', 'ls-files', '--cached', '--others', '--exclude-standard'],
                cwd=self.project_root,
                capture_output=True,
                text=True,
                timeout=30
            )
            if result.returncode == 0:
                return set(result.stdout.strip().splitlines())
        except Exception:
            pass
        return None

    def get_file_type(self, file_path: Path) -> Optional[str]:
        """Detect file type based on patterns"""
        return classify_path(str(file_path.relative_to(self.project_root)))

    @staticmethod
    def _looks_binary(file_path: Path) -> bool:
        """NUL byte in the first 8KB — the heuristic `git diff` uses."""
        try:
            with open(file_path, 'rb') as fh:
                return b'\0' in fh.read(8192)
        except OSError:
            return False

    def extract_component_name(self, file_path: Path, content: str) -> str:
        """Extract component/function name from file content"""
        ext = file_path.suffix
        file_name = file_path.stem

        # For JS/TS files, try to extract component name
        if ext in {'.jsx', '.tsx', '.ts', '.js', '.cjs', '.mjs'}:
            # Match: export function ComponentName / export const ComponentName / function ComponentName
            patterns = [
                r'export\s+(?:default\s+)?(?:function|const)\s+(\w+)',
                r'function\s+(\w+)',
                r'export\s+default\s+(\w+)',
            ]

            for pattern in patterns:
                match = re.search(pattern, content)
                if match:
                    return match.group(1)

        # For Python files, try to extract class or function name
        elif ext == '.py':
            patterns = [
                r'class\s+(\w+)',
                r'def\s+(\w+)',
            ]
            for pattern in patterns:
                match = re.search(pattern, content)
                if match:
                    return match.group(1)

        # For Rust files
        elif ext == '.rs':
            patterns = [
                r'pub\s+fn\s+(\w+)',
                r'fn\s+(\w+)',
                r'pub\s+struct\s+(\w+)',
                r'struct\s+(\w+)',
            ]
            for pattern in patterns:
                match = re.search(pattern, content)
                if match:
                    return match.group(1)

        # For Go files
        elif ext == '.go':
            patterns = [
                r'func\s+(\w+)',
                r'type\s+(\w+)',
            ]
            for pattern in patterns:
                match = re.search(pattern, content)
                if match:
                    return match.group(1)

        # For Ruby files
        elif ext == '.rb':
            patterns = [
                r'class\s+(\w+)',
                r'module\s+(\w+)',
                r'def\s+(\w+)',
            ]
            for pattern in patterns:
                match = re.search(pattern, content)
                if match:
                    return match.group(1)

        return file_name

    def count_lines(self, content: str) -> int:
        """Count lines in file"""
        return len(content.splitlines())

    def newest_mtime(self) -> Optional[float]:
        """The newest mtime among the files `scan_directory` would return.

        A cheap staleness probe for callers that cache a scan's result:
        if nothing in the tree is newer than when the cache was built,
        the cache still describes the tree.

        Deliberately shares `scan_directory`'s membership rules —
        SKIP_DIRS, `is_ignored_path`, and the git file list — by walking
        the same way rather than by walking everything. Two reasons, and
        the second is the load-bearing one:

          * `target/` and `node_modules/` are rewritten by builds that
            change no tracked file. A probe that saw them would report
            every tree as stale forever, which is the same as having no
            cache at all. `templedb-rust`'s checkout has a 5 GB
            `target/` beside 49 tracked files.
          * A membership rule that only one of the two uses drifts.
            Staleness has to be asked about exactly the set the scan
            would write, or the answer is about a different tree.

        Stats rather than reads: no hashing, no `get_file_type`, no
        content. Returns None for a tree with no qualifying files, which
        the caller must not read as "fresh" — there is nothing to
        compare and a scan is the only way to find out.
        """
        newest = None
        for root, dirs, files in os.walk(self.project_root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for file_name in files:
                file_path = Path(root) / file_name
                rel_path = str(file_path.relative_to(self.project_root))
                if is_ignored_path(rel_path):
                    continue
                if self._git_files is not None and rel_path not in self._git_files:
                    continue
                try:
                    # `stat`, which follows symlinks, because
                    # `scan_directory` skips broken links via
                    # `.exists()` and reads through good ones.
                    mtime = file_path.stat().st_mtime
                except OSError:
                    # A file that cannot be stat'd is one
                    # `scan_directory` would also drop. Not evidence of
                    # freshness either way.
                    continue
                if newest is None or mtime > newest:
                    newest = mtime
        return newest

    def scan_directory(self) -> List[ScannedFile]:
        """Recursively scan directory and return list of tracked files.

        Paths this refuses to return are recorded in `self.skipped_files` so
        callers can say so. A scan that drops a file and reports success is
        indistinguishable from one that had nothing to drop.
        """
        scanned_files = []
        self.skipped_files = []

        for root, dirs, files in os.walk(self.project_root):
            # Filter out directories to skip
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]

            for file_name in files:
                file_path = Path(root) / file_name

                # Skip if it's a broken symlink
                if not file_path.exists():
                    continue

                rel_path = str(file_path.relative_to(self.project_root))

                # Declared out of scope — checked before the git filter so
                # debris is dropped even in a repo that happens to track it.
                if is_ignored_path(rel_path):
                    continue

                # If in a git repo, respect .gitignore by filtering against git's file list
                if self._git_files is not None and rel_path not in self._git_files:
                    continue

                # Detect file type
                file_type = self.get_file_type(file_path)
                if not file_type:
                    # Unrecognised is not the same as out of scope. When git
                    # is the authority for membership and git tracks this
                    # path, the user has already declared it part of the
                    # project, so dropping it would lose work — silently,
                    # since the commit still reports success for the files
                    # it did see. Fall back to a generic type instead.
                    if self._git_files is not None:
                        file_type = (GENERIC_BINARY_TYPE
                                     if self._looks_binary(file_path)
                                     else GENERIC_TEXT_TYPE)
                    else:
                        # No authority says this belongs; skip, but on the
                        # record.
                        self.skipped_files.append(rel_path)
                        continue

                # For binary asset types, skip text analysis — ContentStore will
                # read them as bytes and store to content_blob (or external file for large).
                if file_type in BINARY_ASSET_TYPES:
                    component_name = None
                    lines_of_code = 0
                else:
                    # Read content for text-based analysis (component name, LOC)
                    try:
                        content = file_path.read_text(encoding='utf-8', errors='ignore')
                    except Exception:
                        # Skip files that can't be read
                        continue
                    component_name = self.extract_component_name(file_path, content)
                    lines_of_code = self.count_lines(content)

                scanned_files.append(ScannedFile(
                    absolute_path=str(file_path),
                    relative_path=rel_path,
                    file_name=file_name,
                    file_type=file_type,
                    component_name=component_name,
                    lines_of_code=lines_of_code
                ))

        return scanned_files

    def get_type_distribution(self, files: List[ScannedFile]) -> Dict[str, int]:
        """Get distribution of file types"""
        distribution = {}
        for file in files:
            distribution[file.file_type] = distribution.get(file.file_type, 0) + 1
        return dict(sorted(distribution.items(), key=lambda x: x[1], reverse=True))
