{
  description = "";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      nixpkgs,
      flake-utils,
      ...
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
        };
        python-packages =
          p: with p; [
          ];
        python = pkgs.python314.withPackages python-packages;
      in
      {
        devShell = pkgs.mkShell {
          packages = with pkgs; [
            python
            ruff
            basedpyright
            uv
          ];

          shellHook = ''
            export PYTHONDONTWRITEBYTECODE=1
            export CC=clang
          '';
        };
      }
    );
}
