# New to Nix? Start here:
#   Language basics:  https://nix.dev/tutorials/nix-language
#   Flakes intro:     https://zero-to-nix.com/concepts/flakes
{
  description = "Modelplane - The open source control plane for AI models";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

    # Unstable nixpkgs, exposed as pkgs.unstable. Used when we need a
    # newer version of a package than the stable channel ships, e.g. uv
    # tracking the latest uv_build releases.
    nixpkgs-unstable.url = "github:NixOS/nixpkgs/nixos-unstable";

    # uv2nix reads a uv workspace's uv.lock and generates Nix derivations
    # for each Python package, using pyproject.nix's build infrastructure.
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs = {
        pyproject-nix.follows = "pyproject-nix";
        nixpkgs.follows = "nixpkgs";
      };
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs = {
        pyproject-nix.follows = "pyproject-nix";
        uv2nix.follows = "uv2nix";
        nixpkgs.follows = "nixpkgs";
      };
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      nixpkgs-unstable,
      pyproject-nix,
      uv2nix,
      pyproject-build-systems,
    }:
    let
      # Set by CI to override the auto-generated dev version.
      buildVersion = null;

      # The composition functions that make up Modelplane.
      functionNames = [
        "compose-aks-cluster"
        "compose-capacity-reservation"
        "compose-civo-cluster"
        "compose-coreweave-cluster"
        "compose-eks-cluster"
        "compose-fleet-scheduler"
        "compose-gke-cluster"
        "compose-inference-class"
        "compose-inference-cluster"
        "compose-inference-gateway"
        "compose-metric-mapping"
        "compose-telemetry-destination"
        "compose-nebius-cluster"
        "compose-serving-stack"
        "compose-vultr-cluster"
        "compose-model-cache"
        "compose-model-deployment"
        "compose-model-endpoint"
        "compose-model-priority-class"
        "compose-model-replica"
        "compose-model-replica-binding"
        "compose-model-route"
        "compose-model-service"
        "compose-upcloud-cluster"
        "compose-usages"
      ];

      supportedSystems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
      ];

      # Semantic version for packages. Uses buildVersion if set by CI,
      # otherwise generates a dev version from git metadata.
      version =
        if buildVersion != null then
          buildVersion
        else if self ? shortRev then
          "v0.1.0-dev.${builtins.toString self.lastModified}.g${self.shortRev}"
        else
          "v0.1.0-dev.${builtins.toString self.lastModified}.g${self.dirtyShortRev}";

      forAllSystems = f: nixpkgs.lib.genAttrs supportedSystems (system: forSystem system f);
      forSystem =
        system: f:
        f {
          inherit system;
          pkgs = import nixpkgs {
            inherit system;
            config.allowUnfreePredicate = pkg: builtins.elem (nixpkgs.lib.getName pkg) [ "upbound" ];
            overlays = [
              (_: _: {
                unstable = import nixpkgs-unstable {
                  inherit system;
                };
              })
              # Current Upbound CLI; nixpkgs' package lags the stable
              # channel (see nix/upbound.nix).
              (import ./nix/upbound.nix)
              # NVIDIA AICR CLI; nixpkgs has no package (see nix/aicr.nix).
              (import ./nix/aicr.nix)
            ];
          };
        };

    in
    {
      checks = forAllSystems (
        { pkgs, ... }:
        import ./nix/checks.nix {
          inherit pkgs self functionNames;
          pythonSet = import ./nix/python.nix {
            inherit
              pkgs
              self
              pyproject-nix
              uv2nix
              pyproject-build-systems
              ;
          };
        }
      );

      # Function runtime images are Linux images, but they're assembled purely
      # from data (a cached interpreter, prebuilt wheels, and our source), so
      # they build on any host - including macOS - with no cross-compilation or
      # emulation. Build individual images with nix build .#<function>-<arch>,
      # or all of them with nix build .#functions.
      packages = forAllSystems (
        { pkgs, ... }:
        let
          functions = import ./nix/functions.nix {
            inherit
              pkgs
              self
              functionNames
              pyproject-nix
              uv2nix
              pyproject-build-systems
              ;
          };
        in
        functions.images
        // {
          functions = functions.all;
        }
      );

      apps = forAllSystems (
        { pkgs, system, ... }:
        let
          deps = import ./nix/deps.nix { inherit pkgs; };
          apps = import ./nix/apps.nix { inherit pkgs; };
          crossplane = deps.crossplane { inherit system; };
          functionsPkg = self.packages.${system}.functions or null;
          pythonSet = import ./nix/python.nix {
            inherit
              pkgs
              self
              pyproject-nix
              uv2nix
              pyproject-build-systems
              ;
          };
        in
        {
          fix = apps.fix { };
          build = apps.build {
            inherit crossplane functionsPkg;
            dockerCredentialUp = pkgs.upbound;
          };
          push = apps.push {
            inherit crossplane version;
            inherit (pkgs) upbound;
          };
          run = apps.run {
            inherit crossplane functionsPkg;
            dockerCredentialUp = pkgs.upbound;
          };
          stop = apps.stop { inherit crossplane; };
          e2e = apps.e2e { inherit crossplane functionsPkg pythonSet; };
          test = apps.test { inherit pythonSet functionNames; };
          stacks = apps.stacks { inherit (pkgs) aicr; };
        }
      );

      devShells = forAllSystems (
        { pkgs, system, ... }:
        let
          deps = import ./nix/deps.nix { inherit pkgs; };
          crossplane = deps.crossplane { inherit system; };
        in
        {
          default = pkgs.mkShell {
            buildInputs = [
              crossplane
              pkgs.upbound
              pkgs.aicr
              pkgs.kubectl
              pkgs.kubernetes-helm
              pkgs.kind
              pkgs.docker-client
              pkgs.unstable.uv
              pkgs.python3
              pkgs.unstable.ruff
              pkgs.unstable.ty
              pkgs.nixfmt
            ];

            shellHook = ''
              export PS1='\[\033[38;2;173;123;252m\][model\[\033[38;2;195;158;253m\]plane]\[\033[0m\] \w \$ '

              source <(kubectl completion bash 2>/dev/null)
              source <(helm completion bash 2>/dev/null)
              source <(kind completion bash 2>/dev/null)

              alias k=kubectl

              # Only greet an interactive shell. nix develop -c runs this hook
              # too, and the banner would land in the command's output.
              if [[ $- == *i* ]]; then
                echo "Modelplane development shell"
                echo ""
                echo "  nix flake check               nix run .#fix"
                echo "  nix run .#build               nix run .#push"
                echo "  nix run .#run                 nix run .#stop"
                echo "  nix run .#stacks"
                echo ""
              fi
            '';
          };
        }
      );
    };
}
