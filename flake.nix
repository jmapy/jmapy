{
  description = "Async JMAP client with typed method chains";

  inputs = {
    nixpkgs.url = "https://flakehub.com/f/NixOS/nixpkgs/0";
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      pyproject-nix,
      uv2nix,
      pyproject-build-systems,
      ...
    }:
    let
      inherit (nixpkgs) lib;

      supportedSystems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
      ];

      forEachSupportedSystem =
        f:
        lib.genAttrs supportedSystems (
          system:
          f {
            inherit system;
            pkgs = nixpkgs.legacyPackages.${system};
          }
        );

      # The Python for the build, tests and dev shell is the one in .python-version,
      # as for uv. Only the minor version counts, since nixpkgs has one release of
      # each: "3.12" or "3.12.7" selects python312. requires-python in pyproject.toml
      # must allow it.
      pythonVersion = lib.versions.majorMinor (lib.fileContents ./.python-version);
      pythonFor =
        pkgs:
        pkgs."python${lib.replaceStrings [ "." ] [ "" ] pythonVersion}"
          or (throw ".python-version asks for Python ${pythonVersion}, which nixpkgs doesn't have");

      workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };
      overlay = workspace.mkPyprojectOverlay { sourcePreference = "wheel"; };

      pythonSets = forEachSupportedSystem (
        { pkgs, ... }:
        (pkgs.callPackage pyproject-nix.build.packages { python = pythonFor pkgs; }).overrideScope (
          lib.composeManyExtensions [
            pyproject-build-systems.overlays.wheel
            overlay
          ]
        )
      );

      # Runtime deps only
      libEnvs = forEachSupportedSystem (
        { system, ... }: pythonSets.${system}.mkVirtualEnv "jmapy-env" workspace.deps.default
      );

      # Includes the dev group (pytest, ruff, basedpyright) at the versions in uv.lock
      testEnvs = forEachSupportedSystem (
        { system, ... }: pythonSets.${system}.mkVirtualEnv "jmapy-test-env" workspace.deps.all
      );
    in
    {
      packages = forEachSupportedSystem (
        { pkgs, system }:
        let
          pythonSet = pythonSets.${system};

          # The library built as a wheel or sdist rather than installed
          distribution =
            buildType:
            (pythonSet.jmapy.override { pyprojectHook = pythonSet.pyprojectDistHook; }).overrideAttrs (old: {
              env = (old.env or { }) // {
                uvBuildType = buildType;
              };
            });
        in
        {
          # Python with the library installed
          default = libEnvs.${system};

          # The wheel and sdist, to look at: CI builds the ones it publishes with `uv build`
          dist = pkgs.symlinkJoin {
            name = "jmapy-dist";
            paths = [
              (distribution "wheel")
              (distribution "sdist")
            ];
          };
        }
      );

      checks = forEachSupportedSystem (
        { pkgs, system }:
        {
          # Every test runs against fakes, so the whole suite fits the sandbox
          pytest = pkgs.runCommand "jmapy-pytest" { nativeBuildInputs = [ testEnvs.${system} ]; } ''
            cp -r ${./.} src && chmod -R +w src && cd src
            pytest -p no:cacheprovider --cov --cov-fail-under=100
            touch $out
          '';
          ruff = pkgs.runCommand "jmapy-ruff" { nativeBuildInputs = [ testEnvs.${system} ]; } ''
            cd ${./.}
            ruff check --no-cache .
            ruff format --check --no-cache .
            touch $out
          '';
          basedpyright =
            pkgs.runCommand "jmapy-basedpyright" { nativeBuildInputs = [ testEnvs.${system} ]; }
              ''
                cd ${./.}
                basedpyright --pythonpath ${testEnvs.${system}}/bin/python
                touch $out
              '';
          # The HTML docs, built warning-free; `nix build .#checks.<system>.docs` to read them
          docs = pkgs.runCommand "jmapy-docs" { nativeBuildInputs = [ testEnvs.${system} ]; } ''
            sphinx-build -W --keep-going -b html -d "$TMPDIR/doctrees" ${./docs} $out
          '';
        }
      );

      formatter = forEachSupportedSystem (
        { pkgs, system }:
        pkgs.writeShellApplication {
          name = "fmt";
          runtimeInputs = [
            # Just the locked ruff, so formatting never waits on a build of the library
            (pythonSets.${system}.mkVirtualEnv "jmapy-fmt-env" { ruff = [ ]; })
            pkgs.nixfmt
            pkgs.findutils
          ];
          text = ''
            # Python: apply ruff's safe fixes, import sorting among them, then format.
            # Whatever is left to fix by hand fails `nix flake check`.
            ruff check --fix --exit-zero --silent .
            ruff format .

            # Nix
            find . -name '*.nix' -not -path './.venv/*' -exec nixfmt {} +
          '';
        }
      );

      devShells = forEachSupportedSystem (
        { pkgs, system }:
        let
          python = pythonFor pkgs;
        in
        {
          # ruff and basedpyright come from the venv via `uv run`, at the locked versions
          default = pkgs.mkShellNoCC {
            packages = [
              self.formatter.${system}
              pkgs.uv
              python
              pkgs.nixfmt
            ]
            ++ lib.optionals pkgs.stdenv.isLinux [ pkgs.glibcLocales ];

            env = {
              UV_PYTHON = lib.getExe python;
              UV_PYTHON_DOWNLOADS = "never";
            };

            shellHook = ''
              # Keep Nix-provided Python packages from leaking into the venv
              unset PYTHONPATH

              if [ ! -d '.venv' ]; then
                uv sync
              fi

              # Commit through the repo's hooks, which run nix fmt and nix flake check
              if [ -d '.githooks' ] && [ "$(git config core.hooksPath)" != '.githooks' ]; then
                git config core.hooksPath .githooks
              fi

              export CUSTOM_PS1="(flake) $PS1"
              echo "Project using $(python --version) and $(nix --version)"
            ''
            + lib.optionalString pkgs.stdenv.isLinux ''
              export LOCALE_ARCHIVE=${pkgs.glibcLocales}/lib/locale/locale-archive
            '';
          };
        }
      );
    };
}
