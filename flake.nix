{
  description = "MIMICK SDK - development shell";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
      ];
      forEachSystem = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      devShells = forEachSystem (pkgs: {
        default = pkgs.mkShell {
          packages = [
            pkgs.go-task
            pkgs.nixfmt
            pkgs.python313
            pkgs.ruff
          ];

          # The SDK and its Python dependencies live in .venv, installed by pip
          # as a runbook image installs them. pip's grpcio wheel looks for
          # libstdc++, which NixOS keeps off the default library path.
          shellHook = ''
            ${pkgs.lib.optionalString pkgs.stdenv.isLinux ''
              export LD_LIBRARY_PATH="${
                pkgs.lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib ]
              }''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
            ''}
            if [ ! -e .venv/bin/python ]; then
              python -m venv .venv
            fi
            source .venv/bin/activate
            if [ ! -e .venv/.installed ] || [ pyproject.toml -nt .venv/.installed ]; then
              pip install --quiet --disable-pip-version-check -e ".[openhtf,dev]" && touch .venv/.installed
            fi
          '';
        };
      });
    };
}
