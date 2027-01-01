{
  description = "TempleDB - Database-native project manager";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    let


      # Build the templedb package for a given pkgs
      mkPackage = pkgs:
        let
          python = pkgs.python3;
          # THIS list is the runtime environment. templedb.nix also carries
          # a propagatedBuildInputs list and nothing imports that file --
          # only docs and version-parsing reference it -- so a dependency
          # added there is silently inert. `dulwich` sat in templedb.nix
          # from 2026-10 onward while `admin gitserver start` died with
          # ModuleNotFoundError on every build, including a fresh one. If
          # you are adding a dependency, add it here.
          pythonEnv = python.withPackages (ps: with ps; [
            pyyaml
            rich
            requests
            cryptography
            fastapi
            uvicorn
            python-multipart
            tree-sitter
            tree-sitter-python
            tree-sitter-javascript

            # Pure-python git, for src/git_server/ (the `admin gitserver`
            # commands). Note this is templedb's OWN git server and is not
            # what serves git://localhost:9419 -- that is NixOS's
            # git-daemon.service, which is why the flake inputs kept
            # resolving while this was broken.
            dulwich

            # Community detection over the entity graph, imported lazily
            # together in services/community_detection_service.py. All
            # three or none: that module imports them as a group.
            networkx
            igraph
            leidenalg
          ]);

          # cr-sqlite extension, loaded at runtime for CRDT sync.
          # _find_crsqlite() in src/sync_engine.py probes
          # <profile>/lib/crsqlite.so, and `home.packages = [ cfg.package ]`
          # links this package's lib/ into the home-manager profile — so
          # shipping it here is what puts it on the search path.
          #
          # This was dropped from the package output before 2026-09-14 and
          # the loss was silent: db_utils swallowed the load failure, so the
          # only symptom was every write to a sync_* table dying inside a
          # trigger with "no such function: crsql_internal_sync_bit". 151
          # consecutive hourly `ingest git` runs failed that way over ten
          # days. Don't remove this without also removing the sync_* shadow
          # tables.
          # SCIP indexer for the `ingest scip` adapter. See
          # nix/scip-typescript.nix for why this is an npx wrapper
          # rather than buildNpmPackage (upstream ships yarn only).
          scip-typescript = pkgs.callPackage ./nix/scip-typescript.nix { };

          crsqlite = pkgs.stdenv.mkDerivation {
            pname = "crsqlite";
            version = "0.16.3";
            src = pkgs.fetchzip {
              url = "https://github.com/vlcn-io/cr-sqlite/releases/download/v0.16.3/crsqlite-linux-x86_64.zip";
              hash = "sha256-F9uTWLanDAjL4btdEHtmNnc1SdHAzbAOYBTPCa4BqJI=";
            };
            # Prebuilt binary — patch interpreter/rpath for nix.
            nativeBuildInputs = [ pkgs.autoPatchelfHook ];
            buildInputs = [ pkgs.stdenv.cc.cc.lib ];
            installPhase = ''
              mkdir -p $out/lib
              cp crsqlite.so $out/lib/
            '';
          };
        in
        pkgs.stdenv.mkDerivation {
          pname = "templedb";
          version = "0.1.0";
          src = ./.;

          nativeBuildInputs = [ pkgs.makeWrapper ];
          dontBuild = true;

          installPhase = ''
            runHook preInstall

            # Drift check: `src = ./.;` uses only git-tracked files. TempleDB's
            # source of truth is the DB (edited via `templedb file set` or
            # `templedb edit <slug>` workspaces); git is only updated by
            # `templedb publish run templedb`.
            # If someone edits through the DB and never publishes, whole modules
            # silently disappear from the build. Fail early with a clear pointer
            # instead of shipping a broken package that errors at runtime with
            # things like "Unknown method: session.last".
            required_files=(
              src/agent/protocol.py
              src/agent/service.py
              src/agent/voice.py
              src/agent/voice.js
              src/agent/voice.html
              src/agent/store.py
              src/cli/commands/agent.py
              src/gui_pages/dashboard.py
              src/nix_ast_parser.py
              # Every write to `entities`/`relations` goes through this.
              # Absent from the build, `ingest`, `doctor entities` and
              # `assert_claim` all ImportError at runtime.
              src/entity_projection.py
              # `cli/__init__.py` imports `impact` eagerly at module
              # level, so an unpublished impact module does not degrade
              # `templedb impact` -- it breaks every command.
              src/cli/commands/impact.py
              src/services/impact_service.py
              # Same eager-import hazard, one module further along:
              # `verify` is imported at module level by cli/__init__.py
              # and itself imports impact_service and the doctor roster.
              src/cli/commands/verify.py
              src/services/verification_service.py
              # Third in the same eager-import chain. `context` is also
              # the MCP server's `templedb_agent_context` backend, so an
              # unpublished copy breaks the agent bridge as well as the
              # CLI.
              src/cli/commands/context.py
              src/services/agent_context.py
              src/services/context_eval.py
              src/services/config_compiler.py
              src/services/nix_store_service.py
            )
            missing=()
            for f in "''${required_files[@]}"; do
              [ -f "$f" ] || missing+=("$f")
            done
            if [ ''${#missing[@]} -gt 0 ]; then
              echo "ERROR: templedb build is missing files that exist in the DB but were never published to git:" >&2
              printf '  - %s\n' "''${missing[@]}" >&2
              echo "" >&2
              echo "Fix: run 'templedb publish run templedb -m \"sync\"' to materialize the DB to git, then rebuild." >&2
              exit 1
            fi

            SITE="$out/${python.sitePackages}"
            mkdir -p "$SITE" "$out/bin" "$out/lib"

            # cr-sqlite extension at the path _find_crsqlite() probes.
            cp ${crsqlite}/lib/crsqlite.so "$out/lib/crsqlite.so"

            # Install all Python packages and modules from src/.
            cp -r src/. "$SITE/"

            # Install root-level Python modules (gui, mcp_server, etc.)
            for f in *.py; do
              [ -f "$f" ] && cp "$f" "$SITE/" || true
            done

            # Bundle SQL migrations alongside the Python modules so
            # `templedb admin db migrate` works out of a stock nix
            # install without needing TEMPLEDB_DEV_MODE=1 to fall back
            # to the checkout. src/migrator.py's `_find_migrations_dir`
            # looks for `migrations/` as a sibling of migrator.py.
            if [ -d migrations ]; then
              mkdir -p "$SITE/migrations"
              cp migrations/*.sql "$SITE/migrations/" 2>/dev/null || true
            fi

            # templedb entry point: bundled _launcher.py (copied via *.py loop
            # above). Runs `from cli import main; main()` after applying dev-mode
            # sys.path preference when TEMPLEDB_DEV_MODE=1. Default behavior
            # (env var unset) is equivalent to `python -m cli`.
            # Design: reports/2026-08-16-nix-profile-staleness-design.html
            # scip + scip-typescript go on the wrapper's PATH, not the
            # user's: the SCIP ingest adapter shells out to both, and
            # scoping them here keeps them available to `templedb ingest
            # scip` without polluting the global environment.
            #
            # This wiring was described as shipped in recap 7
            # (2026-09-05) but was absent from flake.nix in every backup
            # from 2026-09-22 onward, so `ingest scip` failed with
            # "scip-typescript not on PATH" for a month while
            # nix/scip-typescript.nix sat in the tree unreferenced.
            # Same silent-package-loss shape as the crsqlite note above.
            # Don't remove without also removing the scip adapter.
            makeWrapper ${pythonEnv}/bin/python3 "$out/bin/templedb" \
              --add-flags "$SITE/_launcher.py" \
              --set PYTHONPATH "$SITE" \
              --prefix PATH : "${pkgs.swi-prolog}/bin" \
              --prefix PATH : "${scip-typescript}/bin" \
              --prefix PATH : "${pkgs.scip}/bin"

            ln -s "$out/bin/templedb" "$out/bin/tdb"

            runHook postInstall
          '';

          meta = with pkgs.lib; {
            description = "Database-native development environment and project manager";
            license = licenses.mit;
          };
        };

      # Home-manager module providing programs.templedb
      homeManagerModule = { config, lib, pkgs, ... }:
        let
          cfg = config.programs.templedb;
        in {
          options.programs.templedb = {
            enable = lib.mkEnableOption "TempleDB";

            package = lib.mkOption {
              type = lib.types.package;
              description = "The templedb package to install.";
            };

            ageKeyFile = lib.mkOption {
              type = lib.types.str;
              default = "${config.home.homeDirectory}/.config/sops/age/keys.txt";
              description = "Path to the age key file used for secret decryption.";
            };

            sync.enable = lib.mkOption {
              type = lib.types.bool;
              default = false;
            };

            sync.port = lib.mkOption {
              type = lib.types.int;
              default = 9420;
              description = "TCP port for sync server.";
            };

            claude.enable = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = "Generate Claude Code settings with TempleDB hooks.";
            };

            claude.hookCommand = lib.mkOption {
              type = lib.types.str;
              default = "${cfg.package}/bin/templedb ai claude hook";
              description = "Command to run as Claude Code hook.";
            };

            claude.mcp = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Register TempleDB MCP server globally so all Claude Code sessions can access TempleDB tools.";
            };

            devWrapper = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = ''
                Path to the dev wrapper script (e.g. "/home/zach/templeDB/templedb").
                When set, systemd services, MCP, and hooks use this instead of the
                nix-profile binary. The dev wrapper handles its own python/PYTHONPATH
                resolution and has fallback logic for missing ./result symlinks.
              '';
            };
          };

          config = let
            templedb-bin = if cfg.devWrapper != null
              then cfg.devWrapper
              else "${cfg.package}/bin/templedb";
          in lib.mkIf cfg.enable (lib.mkMerge [
            {
              home.packages = [ cfg.package ];
            }

            # When devWrapper is set, override hookCommand to use it
            (lib.mkIf (cfg.devWrapper != null) {
              programs.templedb.claude.hookCommand = lib.mkDefault "${templedb-bin} ai claude hook";
            })

            (lib.mkIf cfg.claude.enable {
              # Generate ~/.claude/settings.json with templedb hooks + optional MCP
              home.file.".claude/settings.json".text = builtins.toJSON ({
                hooks = {
                  PreToolUse = [
                    {
                      matcher = "Bash";
                      hooks = [
                        {
                          type = "command";
                          command = cfg.claude.hookCommand;
                          arguments = ["pre-tool" "bash"];
                        }
                      ];
                    }
                  ];
                  PostToolUse = [
                    {
                      matcher = "Bash";
                      hooks = [
                        {
                          type = "command";
                          command = cfg.claude.hookCommand;
                          arguments = ["post-tool" "bash"];
                        }
                      ];
                    }
                  ];
                  Notification = [
                    {
                      matcher = "";
                      hooks = [
                        {
                          type = "command";
                          command = cfg.claude.hookCommand;
                          arguments = ["notify"];
                        }
                      ];
                    }
                  ];
                };
                permissions = {
                  allow = [
                    "Bash(templedb:*)"
                    "Bash(python3:*)"
                    "Bash(nix:*)"
                    "Bash(nix-shell:*)"
                    "Bash(npm:*)"
                    "Bash(ls:*)"
                    "Bash(systemctl:*)"
                    "Bash(journalctl:*)"
                    "Bash(gh:*)"
                    "Bash(jq:*)"
                    "Read(//home/**)"
                    "Read(//tmp/**)"
                    "Read(//etc/**)"
                    "Read(//nix/store/**)"
                    "WebSearch"
                  ];
                  deny = [];
                };
              });
            })

            (lib.mkIf (cfg.claude.enable && cfg.claude.mcp) {
              # Global ~/.mcp.json so TempleDB MCP tools are available in all projects
              home.file.".mcp.json".text = builtins.toJSON {
                mcpServers = {
                  templedb = {
                    command = "${templedb-bin}";
                    args = ["ai" "mcp" "serve"];
                  };
                };
              };
            })

            (lib.mkIf cfg.sync.enable {
              systemd.user.services.templedb-sync = {
                Unit = {
                  Description = "TempleDB Sync Server";
                  After = [ "network-online.target" ];
                  Wants = [ "network-online.target" ];
                };
                Service = {
                  Type = "simple";
                  ExecStart = "${templedb-bin} sync serve --port ${toString cfg.sync.port}";
                  Restart = "on-failure";
                  RestartSec = 10;
                  Environment = [ "PYTHONUNBUFFERED=1" ]
                    ++ lib.optionals (cfg.devWrapper != null) [
                      "PATH=/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin:/usr/bin:/bin"
                    ];
                };
                Install.WantedBy = [ "default.target" ];
              };
            })
          ]);
        };

    in
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
      in
      {
        packages = {
          templedb = mkPackage pkgs;
          default = mkPackage pkgs;
          # Exposed so `nix build .#scip-typescript` can re-derive the
          # hash independently of a full templedb build.
          scip-typescript =
            pkgs.callPackage ./nix/scip-typescript.nix { };
        };

        devShells.default = pkgs.mkShell {
          name = "projdb-dev";
          packages = with pkgs; [
            sqlite
            pkg-config
            sops
            age
            git
            just
            google-cloud-sdk

            # dev-mode `ingest scip` bypasses the nix wrapper, so the
            # indexer and the SCIP reader have to be on the shell PATH
            # too, not only the wrapper's.
            scip
            (callPackage ./nix/scip-typescript.nix { })

            # Python env with all templedb dependencies
            (python3.withPackages (ps: with ps; [
              pyyaml rich requests cryptography fastapi uvicorn python-multipart httpx
              tree-sitter tree-sitter-python tree-sitter-javascript

              # Test runner. Listed here because the suite could not be run
              # from this shell at all without it: tests/agent/conftest.py
              # imports pytest at module level, so every file under
              # tests/agent/ failed at COLLECTION with ModuleNotFoundError,
              # and there is no justfile offering another entry point. The
              # env above is the runtime closure; a test dep belongs in it
              # only because this shell is also how the suite is run.
              pytest

              # pytest-timeout and pytest-xdist, so the two flags the
              # suite is actually run with resolve from this shell
              # instead of from a hand-rolled `nix-shell -p`.
              #
              # Measured 2026-12-06: `-n 8` takes the suite from 120s to
              # ~40s on 8 cores with identical counts (1454/2/1), and
              # needs no conftest change -- both conftests already
              # mkstemp their DB at module import, which gives each
              # worker its own, and pytest's tmp_path is worker-scoped.
              #
              # The reason to DECLARE them rather than keep improvising:
              # an ad-hoc shell resolves a different pytest (9.0.3) than
              # this one pins (9.1.1), so the suite was being validated
              # against a runner the project does not specify. Each new
              # ad-hoc package set also builds its own env derivation,
              # where a warm `nix develop` here is 4s.
              pytest-timeout
              pytest-xdist
            ]))
          ];
          shellHook = ''
            export RUST_BACKTRACE=1
            echo "templedb dev shell loaded"
            echo "GUI available: templedb gui"
          '';
        };
      }
    ) // {
      # homeManagerModules is a system-independent output
      homeManagerModules.default = homeManagerModule;
    };
}
