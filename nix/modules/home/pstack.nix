{ config, lib, pkgs, ... }:

let
  local = "${config.home.homeDirectory}/dotfiles/agents/pstack";
  manifest = builtins.fromJSON (builtins.readFile ../../../tools/symlink-guard/links.json);
  names = lib.attrNames (lib.filterAttrs (_: type: type == "directory")
    (builtins.readDir ../../../agents/pstack/skills));
  collisions = lib.intersectLists names manifest.skills;
in
{
  assertions = [{
    assertion = collisions == [];
    message = "pstack skills collide with agents/skills: ${toString collisions}";
  }];

  home.file = builtins.listToAttrs (lib.concatMap (root:
    map (name: lib.nameValuePair "${root}/${name}" {
      source = config.lib.file.mkOutOfStoreSymlink "${local}/skills/${name}";
      force = true;
    }) names
  ) manifest.skillRoots);
  home.activation.pstackState = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    run mkdir -p ${lib.escapeShellArg "${config.home.homeDirectory}/.local/state/pstack"}
  '';

  launchd.agents.pstack-upstream = lib.mkIf pkgs.stdenv.isDarwin {
    enable = true;
    config = {
      Label = "es.qnury.pstack-upstream";
      ProgramArguments = [ "${pkgs.python3}/bin/python3" "${local}/sync-upstream.py" "--notify" ];
      EnvironmentVariables.PATH = lib.concatStringsSep ":" [
        "${config.home.homeDirectory}/.local/bin"
        "/etc/profiles/per-user/${config.home.username}/bin"
        "/run/current-system/sw/bin"
        "/opt/homebrew/bin"
        "/usr/bin"
        "/bin"
      ];
      RunAtLoad = true;
      StartInterval = 86400;
      ProcessType = "Background";
      StandardOutPath = "${config.home.homeDirectory}/.local/state/pstack/upstream.log";
      StandardErrorPath = "${config.home.homeDirectory}/.local/state/pstack/upstream.log";
    };
  };
}
