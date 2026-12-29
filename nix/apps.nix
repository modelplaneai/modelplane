# Development commands (nix run .#<app>).
#
# Apps run outside the Nix sandbox with full filesystem and network access.
# Each app declares its tool dependencies via runtimeInputs with inheritPath
# set to false, ensuring apps only use explicitly declared tools.
{ pkgs }:
{
  # Auto-fix linting and formatting issues across all languages.
  fix = _: {
    type = "app";
    meta.description = "Auto-fix lint and formatting issues";
    program = pkgs.lib.getExe (
      pkgs.writeShellApplication {
        name = "modelplane-fix";
        runtimeInputs = [
          pkgs.findutils
          pkgs.unstable.ruff
          pkgs.statix
          pkgs.deadnix
          pkgs.nixfmt
          pkgs.shellcheck
          pkgs.shfmt
          pkgs.gnupatch
          pkgs.addlicense
          pkgs.unstable.uv
        ];
        inheritPath = false;
        text = ''
          echo "Adding missing license headers..."
          addlicense -l apache -c "The Modelplane Authors." \
            -ignore '**/*.toml' \
            -ignore '**/*.yaml' \
            -ignore '**/*.yml' \
            functions/ docs/utils/validate/ hack/ e2e/ nix.sh

          echo "Formatting and linting Nix..."
          statix fix .
          find . -name '*.nix' -type f -exec deadnix --edit {} +
          find . -name '*.nix' -type f -exec nixfmt {} +

          echo "Formatting and linting shell..."
          find . -name '*.sh' -type f | while read -r script; do
            shellcheck --format=diff "$script" | patch -p1 || true
            shfmt -w "$script"
          done
          find . -name '*.sh' -type f -exec shellcheck {} +

          echo "Formatting and linting Python..."
          ruff format functions/ docs/utils/validate/ hack/ e2e/
          ruff check --fix functions/ docs/utils/validate/ hack/ e2e/

          echo "Refreshing uv.lock..."
          uv lock
        '';
      }
    );
  };

  # Build the Crossplane project. Materialises the Nix-built function runtime
  # images into _output/functions/ before invoking the CLI, which loads them
  # via the Tarball function source in crossplane-project.yaml.
  #
  # This is also the schema generation entrypoint. crossplane project build
  # generates the Pydantic models under schemas/python/ from both the XRDs in
  # apis/ and the project's dependency CRDs, and writes schemas/.lock.json.
  # (crossplane dependency update-cache, which the build calls internally, only
  # regenerates the dependency half; the XRD-derived models are written by the
  # build itself.)
  #
  # Schema generation is additive: it overwrites the files it generates but
  # never removes models or lock entries for XRDs or dependencies that have been
  # dropped or renamed. We delete schemas/ first so the result reflects only the
  # current XRDs and dependencies. Everything under schemas/ is generated (the
  # per-language bindings and the language-agnostic .lock.json), so it's safe to
  # remove wholesale and let the build recreate it.
  #
  # docker-credential-up remains available for resolving any dependencies that
  # require registry authentication.
  build =
    {
      crossplane,
      dockerCredentialUp,
      functionsPkg,
    }:
    {
      type = "app";
      meta.description = "Build the Crossplane project and regenerate schemas";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-build";
          runtimeInputs = [
            crossplane
            dockerCredentialUp
            pkgs.coreutils
          ];
          inheritPath = false;
          text = ''
            mkdir -p _output
            rm -f _output/functions
            ln -s ${functionsPkg} _output/functions

            rm -rf schemas
            crossplane project build "$@"
          '';
        }
      );
    };

  # Build the project and run it in a local dev control plane (a KIND cluster
  # with its own OCI registry, managed by `crossplane project run`). This is
  # the fast local iteration loop: no real registry push - the CLI sideloads
  # packages into the local registry itself.
  run =
    {
      crossplane,
      dockerCredentialUp,
      functionsPkg,
    }:
    {
      type = "app";
      meta.description = "Build and run the project in a local dev control plane";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-run";
          runtimeInputs = [
            crossplane
            dockerCredentialUp
            pkgs.coreutils
            pkgs.kind
            pkgs.kubectl
            pkgs.docker-client
            pkgs.nix
          ];
          inheritPath = false;
          text = ''
            mkdir -p _output
            rm -f _output/functions
            ln -s ${functionsPkg} _output/functions

            # The CLI's default --timeout of 5m covers waiting for the
            # installed configuration to become healthy, which first-time
            # image pulls through nix.sh's Docker-in-Docker daemon regularly
            # exceed. Default to a longer wait; an explicit --timeout on the
            # command line still wins.
            timeout_args=(--timeout 15m)
            for arg in "$@"; do
              case "$arg" in
                --timeout | --timeout=*) timeout_args=() ;;
              esac
            done

            # Pin Crossplane to the version e2e/environment.py uses: without a
            # pin the CLI installs the latest release
            version_args=(--crossplane-version=2.4.0)
            for arg in "$@"; do
              case "$arg" in
                --crossplane-version | --crossplane-version=*) version_args=() ;;
              esac
            done

            # Skip the default ManagedResourceActivationPolicy: it activates
            # every MRD each installed provider ships, and this project pulls
            # in the full AWS/GCP/Azure provider families. The compositions
            # activate exactly the MRs they compose.
            #
            # On failure, dump the package revision state: installs time out
            # with only "context deadline exceeded", and under nix.sh the
            # cluster is gone by the time anyone can look at it.
            if ! crossplane project run --no-default-mrap "''${timeout_args[@]}" "''${version_args[@]}" "$@"; then
              echo ""
              echo "crossplane project run failed; package revision state:"
              for cluster in $(kind get clusters 2>/dev/null); do
                kind export kubeconfig --name "$cluster" >/dev/null 2>&1 || true
              done
              kubectl get pkgrev || true
              kubectl get pkgrev -o yaml || true
              failed=1
            else
              # The control plane is up and healthy - finish the setup the
              # install guide otherwise does by hand. prerequisites.yaml
              # carries the modelplane-system namespace, composition RBAC, and
              # the DeploymentRuntimeConfigs and ImageConfigs for provider-helm
              # and provider-kubernetes.
              kubectl apply -f docs/manifests/install/prerequisites.yaml

              # crossplane project run installs providers before
              # prerequisites.yaml is applied, and Crossplane resolves
              # ImageConfig runtime configs only at ProviderRevision creation -
              # so both providers come up on the default runtime config:
              # provider-helm without the RBAC granted above, and
              # provider-kubernetes without --sanitize-secrets. Point each at
              # its DeploymentRuntimeConfig explicitly.
              kubectl patch provider.pkg.crossplane.io upbound-provider-helm --type merge \
                -p '{"spec":{"runtimeConfigRef":{"apiVersion":"pkg.crossplane.io/v1beta1","kind":"DeploymentRuntimeConfig","name":"provider-helm-modelplane"}}}'
              kubectl patch provider.pkg.crossplane.io upbound-provider-kubernetes --type merge \
                -p '{"spec":{"runtimeConfigRef":{"apiVersion":"pkg.crossplane.io/v1beta1","kind":"DeploymentRuntimeConfig","name":"provider-kubernetes-modelplane"}}}'
            fi

            # When running via nix.sh, the cluster lives inside the container's
            # Docker daemon and would vanish when the container exits. Drop into
            # a dev shell so the user can interact with it before exiting -
            # after a failure, that's where to debug the cluster.
            if [ "''${NIX_SH_CONTAINER:-}" = "1" ]; then
              echo ""
              echo "Entering development shell (exit to stop)..."
              exec nix develop
            fi

            exit "''${failed:-0}"
          '';
        }
      );
    };

  # Push the Crossplane project to a registry, then append the package's
  # Upbound Marketplace extensions to the pushed image. Uses a dev version tag
  # unless --tag is passed, e.g.: nix run .#push -- --tag v0.1.0
  #
  # The Marketplace renders package assets from a well-known extensions image
  # layout: icons/ (committed under extensions/), readme/readme.md (copied
  # from README.md), and release-notes/ (included when a release_notes.md
  # exists in the working directory - CI writes it on release runs).
  push =
    {
      crossplane,
      upbound,
      version,
    }:
    {
      type = "app";
      meta.description = "Push the Crossplane project to a registry";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-push";
          # upbound provides both docker-credential-up, which the Crossplane
          # CLI uses to authenticate the push, and up, which appends the
          # extensions.
          runtimeInputs = [
            crossplane
            upbound
            pkgs.coreutils
            pkgs.yq-go
          ];
          inheritPath = false;
          text = ''
            if [[ ! " $* " =~ " --tag " ]]; then
              echo "Pushing with tag: ${version}"
              set -- --tag "${version}" "$@"
            fi
            crossplane project push "$@"

            tag=""
            while [ $# -gt 1 ]; do
              if [ "$1" = "--tag" ]; then tag="$2"; fi
              shift
            done
            repository=$(yq '.spec.repository' crossplane-project.yaml)

            extensions=$(mktemp -d)
            trap 'rm -rf "$extensions"' EXIT
            cp -R extensions/. "$extensions/"
            mkdir -p "$extensions/readme"
            cp README.md "$extensions/readme/readme.md"
            if [ -f release_notes.md ]; then
              mkdir -p "$extensions/release-notes"
              cp release_notes.md "$extensions/release-notes/"
            fi

            echo "Appending Marketplace extensions to $repository:$tag"
            up alpha xpkg append "$repository:$tag" --extensions-root "$extensions"
          '';
        }
      );
    };

  # Tear down the local dev control plane created by `nix run .#run`, removing
  # its KIND cluster and OCI registry.
  stop =
    { crossplane }:
    {
      type = "app";
      meta.description = "Tear down the local dev control plane";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-stop";
          runtimeInputs = [
            crossplane
            pkgs.kind
            pkgs.docker-client
          ];
          inheritPath = false;
          text = ''
            crossplane project stop "$@"
          '';
        }
      );
    };

  # Run the composition functions' unit tests outside the sandbox, against the
  # same virtualenvs nix flake check uses. With no function named it runs every
  # function's tests, each in a pytest session of its own because every
  # function's package is named `function`. Arguments after the function name
  # go to pytest, e.g. nix run .#test -- compose-usages -k namespace.
  test =
    {
      pythonSet,
      functionNames,
    }:
    let
      venvs = map (name: {
        inherit name;
        venv = pythonSet.mkVirtualEnv "${name}-test-env" {
          ${name} = [ ];
          pytest = [ ];
        };
      }) functionNames;
      cases = pkgs.lib.concatMapStrings (v: ''
        ${v.name}) python=${v.venv}/bin/python ;;
      '') venvs;
    in
    {
      type = "app";
      meta.description = "Run the composition functions' unit tests";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-test";
          runtimeInputs = [ pkgs.coreutils ];
          inheritPath = false;
          text = ''
            run() {
              local fn="$1" python
              shift
              case "$fn" in
                ${cases}
                *)
                  echo "no such function: $fn" >&2
                  return 2
                  ;;
              esac
              "$python" -m pytest "functions/$fn/tests" "$@"
            }

            if [ $# -gt 0 ] && [[ "$1" != -* ]]; then
              run "$@"
              exit
            fi

            # pytest exits 5 when it runs no tests, as when -k selects none of
            # a function's. That's a failure only if no function ran any.
            failed=()
            ran=false
            for fn in ${pkgs.lib.concatStringsSep " " functionNames}; do
              code=0
              run "$fn" "$@" || code=$?
              case "$code" in
                0) ran=true ;;
                5) ;;
                *) failed+=("$fn") ;;
              esac
            done
            if [ ''${#failed[@]} -gt 0 ]; then
              echo "failed: ''${failed[*]}" >&2
              exit 1
            fi
            if [ "$ran" = false ]; then
              echo "no tests ran" >&2
              exit 5
            fi
          '';
        }
      );
    };

  # Run the two-cluster local end-to-end test: a workload kind cluster
  # registered via source: Existing (serving stack + model) and a control-plane
  # cluster (crossplane + the Configuration). Two clusters because the
  # control-plane and workload layers both install the Gateway API CRDs and
  # collide on a single cluster. See e2e/README.md.
  #
  # With no argument it brings the environment up and applies the manifests,
  # --no-apply stops short of the manifests, --verify then runs the tests in
  # e2e/tests/ (passing any further arguments to pytest), --test runs them
  # against an environment that's already up, and --clean tears it all down.
  # --cloud <cloud> brings the environment up as that cloud's leg instead -
  # KWOK-faked GPU pools and the cloud's ServingStack, no model - and runs the
  # tests in e2e/clouds/; it always verifies, with --no-apply to stop short of
  # the ServingStack and --test to rerun the tests alone. This app
  # materialises the Nix-built function images (as `run` does) for crossplane
  # project run to load.
  e2e =
    {
      crossplane,
      functionsPkg,
      pythonSet,
    }:
    let
      # What e2e/ imports: pytest, the Kubernetes client, and the generated
      # models it reads Modelplane's status with. pydantic is declared here
      # rather than on crossplane-models, whose pyproject.toml the Crossplane
      # CLI generates.
      venv = pythonSet.mkVirtualEnv "modelplane-e2e-env" {
        pytest = [ ];
        pytest-xdist = [ ];
        kubernetes = [ ];
        crossplane-models = [ ];
        pydantic = [ ];
        pyyaml = [ ];
      };
    in
    {
      type = "app";
      meta.description = "Run the local two-cluster end-to-end test";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-e2e";
          runtimeInputs = [
            crossplane
            venv
            pkgs.coreutils
            pkgs.kind
            pkgs.kubectl
            pkgs.docker-client
          ];
          inheritPath = false;
          text = ''
            mkdir -p _output
            rm -f _output/functions
            ln -s ${functionsPkg} _output/functions

            case "''${1:-}" in
              "") exec python -m e2e.environment up ;;
              --no-apply) exec python -m e2e.environment up --no-apply ;;
              --clean) exec python -m e2e.environment down ;;
              --verify)
                shift
                python -m e2e.environment up
                exec python -m pytest e2e/tests \
                  -o log_cli=true --log-cli-level=INFO "$@"
                ;;
              --test)
                shift
                exec python -m pytest e2e/tests \
                  -o log_cli=true --log-cli-level=INFO "$@"
                ;;
              --dynamo)
                shift
                case "''${1:-}" in
                  "")
                    python -m e2e.environment up --dynamo
                    exec python -m pytest e2e/dynamo \
                      -n 3 --dist=loadgroup --durations=6 \
                      -o log_cli=true --log-cli-level=INFO
                    ;;
                  --test)
                    shift
                    exec python -m pytest e2e/dynamo \
                      -n 3 --dist=loadgroup --durations=6 \
                      -o log_cli=true --log-cli-level=INFO "$@"
                    ;;
                  *)
                    echo "usage: nix run .#e2e -- --dynamo [--test [pytest args...]]" >&2
                    exit 2
                    ;;
                esac
                ;;
              --cloud)
                shift
                cloud="''${1:?--cloud needs a cloud, e.g. --cloud eks}"
                shift
                case "''${1:-}" in
                  "")
                    python -m e2e.environment up --cloud "$cloud"
                    exec python -m pytest e2e/clouds --cloud "$cloud" \
                      -o log_cli=true --log-cli-level=INFO
                    ;;
                  --no-apply) exec python -m e2e.environment up --cloud "$cloud" --no-apply ;;
                  --test)
                    shift
                    exec python -m pytest e2e/clouds --cloud "$cloud" \
                      -o log_cli=true --log-cli-level=INFO "$@"
                    ;;
                  *)
                    echo "usage: nix run .#e2e -- --cloud <cloud>" \
                      "[--no-apply | --test [pytest args...]]" >&2
                    exit 2
                    ;;
                esac
                ;;
              *)
                echo "usage: nix run .#e2e -- [--no-apply |" \
                  "--verify [pytest args...] | --test [pytest args...] |" \
                  "--dynamo [--test [pytest args...]] |" \
                  "--cloud <cloud> [--no-apply | --test [pytest args...]] |" \
                  "--clean]" >&2
                exit 2
                ;;
            esac
          '';
        }
      );
    };

  # Regenerate the AICR-derived serving stack component lists (see
  # design/serving-stack-generation.md). Writes
  # functions/compose-serving-stack/function/stacks/clouds/generated/aicr/,
  # then formats and lints exactly what it wrote so `nix flake check`'s
  # python check passes on the output. The generator asserts the aicr on
  # PATH matches its pin, so bumping aicr means updating nix/aicr.nix and
  # generate.py together. Extra args name the clouds to regenerate, e.g.:
  # nix run .#stacks -- gke
  stacks =
    { aicr }:
    {
      type = "app";
      meta.description = "Regenerate the AICR-derived serving stack lists";
      program = pkgs.lib.getExe (
        pkgs.writeShellApplication {
          name = "modelplane-stacks";
          runtimeInputs = [
            aicr
            (pkgs.python312.withPackages (ps: [ ps.pyyaml ]))
            pkgs.unstable.ruff
          ];
          inheritPath = false;
          text = ''
            python3 functions/compose-serving-stack/generate.py "$@"
            ruff format functions/compose-serving-stack/function/stacks/clouds/generated/
            ruff check functions/compose-serving-stack/function/stacks/clouds/generated/
          '';
        }
      );
    };
}
