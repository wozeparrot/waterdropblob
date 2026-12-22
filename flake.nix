{
  description = "ultralight experiment tracker";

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
        pythonPackages = pkgs.python314Packages;
        waterdropblob = pythonPackages.buildPythonPackage {
          pname = "waterdropblob";
          version = "0.1.0";
          pyproject = true;
          src = pkgs.lib.cleanSource ./.;

          build-system = [ pythonPackages.uv-build ];


          doCheck = true;
          checkPhase = ''
            runHook preCheck
            PYTHONPATH=src python -m unittest discover -s tests -v
            runHook postCheck
          '';

          pythonImportsCheck = [ "waterdropblob" ];
          postInstall = ''
            test -f "$out/${pythonPackages.python.sitePackages}/waterdropblob/_static/index.html"
            test -f "$out/${pythonPackages.python.sitePackages}/waterdropblob/_static/app.js"
            test -f "$out/${pythonPackages.python.sitePackages}/waterdropblob/_static/vendor/alpine.js"
            test -f "$out/${pythonPackages.python.sitePackages}/waterdropblob/_static/vendor/alpine.LICENSE"
          '';

          meta = {
            description = "ultralight experiment tracker";
            mainProgram = "waterdropblob";
          };
        };
        app = {
          type = "app";
          program = "${waterdropblob}/bin/waterdropblob";
          meta = {
            description = "Launch the waterdropblob local experiment dashboard";
          };
        };
      in
      {
        packages = {
          inherit waterdropblob;
          default = waterdropblob;
        };
        apps = {
          waterdropblob = app;
          default = app;
        };
        checks = {
          inherit waterdropblob;
        };

        devShells = {
          default = pkgs.mkShell {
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
        };
      }
    );
}
