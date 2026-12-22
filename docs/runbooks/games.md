# Game servers: Minecraft, Terraria, Factorio

Each game is a choice under **What to run**: a server of your own, in a
container of its own, for you and the friends you let in, over Tailscale.
Nothing is listed publicly or open to the internet. Why it is built this
way: [ADR 0012](../adr/0012-game-servers.md).

| Game | Players type, in the game | Guest | Each player needs |
|---|---|---|---|
| Minecraft | `minecraft.nullbill.internal:25565` (`10.42.8.25:25565`) under **Multiplayer, Add Server** | 2025 | Minecraft: Java Edition, signed in |
| Terraria | `terraria.nullbill.internal` (`10.42.8.26`), then port `7777`, under **Multiplayer, Join via IP** | 2026 | Terraria on a computer |
| Factorio | `factorio.nullbill.internal:34197` (`10.42.8.27:34197`) under **Multiplayer, Connect to address** | 2027 | Factorio, signed in to factorio.com |

The **Services** page shows each address as it is on your server, and the
version the server runs. A player's game must be that same version
([When a game updates](#when-a-game-updates)).

## 1. Turn a game on

**You need:** the setup page. For Minecraft, to have read its EULA
(<https://aka.ms/MinecraftEULA>): the server runs only once you agree.

1. On the **Setup** page, in **What to run**, tick the game under **Game
   servers**. The memory meter shows what it takes: about 1.5 GiB for
   Minecraft and 0.75 GiB each for Terraria and Factorio, since a container
   counts at half its limit.
2. For Minecraft, tick **I agree to the Minecraft EULA** beside it.
3. For Minecraft and Factorio, type your player name beside **Admins** if
   you want to be an admin in the game (several names: commas between
   them). Terraria has no admins.
4. Press **Save and plan**, then **Run setup**. The stage **Set up the game
   servers** installs each server, waits until it has made its world and
   answers, and makes the admins.
5. **Run the checks** shows each game's checks: the server runs the planned
   version and answers, its admins are those you named, and Minecraft
   reaches the account service it asks about each player.

Then open the game on a device with Tailscale and type the address from
the **Services** page.

## 2. Let a friend join

**You need:** the friend's Tailscale login.

On the page open **Access**, **People**, add the person or change them, and
tick the game ([add-person.md](add-person.md)). It is in force as soon as
the page says so, without a setup run. The steps the page writes for them
say which game and version they need and what to type.

A friend reaches only what you ticked: the game's one port, nothing else on
the server.

- Minecraft and Factorio ask the game's maker who each player is, so a
  friend plays under their own account's name.
- Terraria has no accounts. If you want one more lock, set a password
  (below) and tell your friends.

## 3. Settings

**You need:** the game ticked under **Setup**, **What to run**.

1. Open the game's row; its settings are under **Settings**.
2. Change what you want. The fields are the settings most people change,
   in the game's own words: game mode, difficulty, players at once, world
   size and seed, a password. **Memory** is the container's; give it more
   for a larger world or more players.
3. Anything else the server can do goes into **Other settings**, one on
   each line as `name = value`, by the server's own name for it
   (`server.properties` for Minecraft, the server's config file for
   Terraria, `server-settings.json` for Factorio).
4. Press **Save and plan**, then **Run setup**. A changed setting restarts
   that server, which saves first. Whoever plays reads in the game's chat
   that it restarts in 30 seconds, and is disconnected for a moment.

If a setting is refused, the line under the form says which and why;
nothing is saved until every line is right.

The same settings are `games.<name>.settings` in `config.yaml` in the
NullBill container (`pct enter 2002`, `/var/lib/nullbill/config.yaml`),
for those who would rather write them:

```yaml
games:
  minecraft:
    settings:
      difficulty: hard          # server.properties, key by key
      max-players: 8
      motd: Our world
  terraria:
    settings:
      worldname: Our world      # the server's config file, key by key
      autocreate: 3             # 1 small, 2 medium, 3 large; only when the world is made
      difficulty: 1             # 0 classic, 1 expert, 2 master, 3 journey
      password: a-word-for-friends
  factorio:
    space_age: true             # the expansion; see below
    settings:
      name: Our factory         # server-settings.json, key by key
      max_players: 8
      game_password: a-word-for-friends
overrides:
  minecraft: {memory_mib: 6144} # more memory: Java's heap gets 4096 MiB of it
```

- NullBill sets a few options itself and refuses them among the settings:
  the port, anything that lists the server publicly or opens a second
  port, and the check of each player's account (`online-mode`,
  `require_user_verification`).
- Settings that shape a new world (seed, world size, hardcore) count only
  when the world is made; the page says so beside each.
- **Factorio's Space Age.** With `space_age: false`, the default, the
  server runs the base game and anyone who owns Factorio can join. With
  `true`, every player must own the expansion. Choose before the first
  setup run: switching it later loads the existing map with other mods
  than it was made with.
- **Memory.** The defaults suit a small world and a few players. Raise
  the memory under the server's **Size** (`overrides.<name>.memory_mib`),
  as for any guest, when the server lags or its log says it ran out of
  memory; the meter above the list shows at once whether that fits, and
  Minecraft's Java gets about two thirds of it as its heap. The rest is
  for Java beside its heap, mods and the world's files: Java takes about
  1 GiB more than its heap, more with mods such as Voxy, and a container
  with nothing left for the world's files reads them from disk over and
  over, slows the whole server and stalls until the game's watchdog stops
  it. Pregenerating with Chunky fills the heap; give the server more memory
  first. Setup may restart the server for a new size.
- **Only while someone plays.** Under **When they run**, set a game to
  **On demand** and it holds no memory while off. You start it on the
  **Services** page; it stops by itself once nobody has played for 30
  minutes, saving its world. A friend cannot start it, so start it before
  they join ([on demand](on-demand.md)).

## 4. More than one server of a game

A second Minecraft for a creative world, a Terraria in master mode beside
the first: each is a server of its own, in a container of its own, with
its own world, settings, admins and friends
([ADR 0016](../adr/0016-more-game-servers.md)).

**You need:** your choices saved, and for Minecraft the EULA agreed to
(once, for every Minecraft server).

1. Under **Setup**, **What to run**, **Game servers**, press **Add a game
   server**. Choose the game and give the server a name, such as
   `Creative world`, and press **Add**.
2. The new server is a row of its own, ticked. Open **Settings of this
   server** in it and set it up as in [Settings](#3-settings).
3. Press **Save and plan**. If the meter says it does not fit, set the
   servers you do not play at the same time to **On demand** under **When
   it runs**: they then share the memory.
4. Press **Run setup**.
5. Under **Access**, **People**, tick the new server for each friend who
   may join it. A friend ticked for one server does not reach the other.

Each server has its own address and the game's usual port, shown on the
**Services** page: a server named `Creative world` answers at
`minecraft-creative-world.nullbill.internal:25565`.

**The agent can do the same.** Ask it, for example "Add two more Minecraft
servers: one creative for the kids, one hard survival with 6 GB". It asks
you once per server in Manual mode and not at all in Auto, and never
agrees to an EULA for you.

**To remove one:** untick it, **Save and plan**, **Run setup** (which asks
before it deletes the server and its world), then open its row and press
**Remove**. The first server of a game is only ever turned off.

In `config.yaml` a further server is an entry under `games` with the game
it is one of and an address from 64 to 127 or 192 to 253 that nothing else
uses:

```yaml
intent:
  workloads: [agents, minecraft, minecraft-creative-world]
games:
  minecraft:
    eula: true
  minecraft-creative-world:
    game: minecraft
    id: 64
    title: Creative world
    settings: {gamemode: creative}
    admins: [your_player_name]
power:
  minecraft-creative-world: {run: on-demand}
```

## 5. Who plays, the log and the console

Open the game's row on the **Services** page. It shows whether the server
answers, how many play (by name for Minecraft and Factorio), the end of
the server's log, and a box that types one line on its console:

```
say Back in ten minutes
whitelist add SomePlayer
kick SomePlayer
/ban SomePlayer
```

The server's answer shows in the log above the box. **Restart** stops the
server, which saves first, and starts it again; players are disconnected
for a moment.

Admins you name on the page are added at each setup run. NullBill never
takes one away; do that on the console (`deop NAME`, `/demote NAME`).

A server that is **Off, on demand** shows nothing here until you press
**Start** on its row.

## 6. Worlds

A server keeps a list of worlds (Factorio: maps) and runs one of them.
The list is in the game's row on the **Services** page. Why it works this
way: [ADR 0019](../adr/0019-game-worlds.md).

- **New world** asks for a name and what the game takes when it makes
  one, then makes it and runs it:

  | Game | What you choose |
  |---|---|
  | Minecraft | seed, world type (normal, flat, large biomes, amplified), hardcore, structures |
  | Terraria | size, difficulty (Classic, Expert, Master, Journey), seed |
  | Factorio | seed, map preset (rich resources, marathon, death world, rail world, ribbon world, island) |

  The world that ran is kept in the list. A large Terraria world takes a
  few minutes to make.
- **Run this one** stops the server, sets the running world aside and
  starts the server with the one you picked.
- **Download** gives you the world as a file: Minecraft a `.zip` of the
  world's folder, Terraria the `.wld`, Factorio the save `.zip`. A running
  server writes its world out first.
- **Upload a world** takes the same kinds of file from your computer: a
  `.zip` of a Minecraft world's folder (the one that holds `level.dat`,
  from `.minecraft/saves` or another server), a Terraria `.wld` (from
  `Documents/My Games/Terraria/Worlds`), a Factorio save `.zip` as it is.
  It joins the list and runs once you press **Run this one**. The server
  checks the file first; a Minecraft world from a newer Minecraft than
  the server's is refused, an older one is upgraded when it runs. A
  Factorio save made with Space Age needs `space_age` on (section 3).
- **Rename** changes the name in the list. **Delete** removes a world
  that does not run, for good, after asking. Nothing else removes one.

If someone is playing, anything that stops the server asks first and says
how many would be disconnected. If the server does not come up with the
world you picked, the one that ran before runs again and the page shows
the server's last lines.

Worlds that do not run use the server's disk; the row says how much is
free. A server keeps at most 24.

The settings that only count when a world is made (Terraria's world
name, size, difficulty and seed; Minecraft's seed and hardcore, section
3) shape the server's first world. For any later one, use **New world**.

Every world, kept ones included, is in the server's container, which the
nightly backup covers once you have a backup disk
([restore-guest.md](restore-guest.md) brings a whole guest back).
**Unticking a game deletes its container with every world in the list**
at the next setup run; the page asks first. Download what you want to
keep before.

The agent on the page does the same when asked ("make a new Expert world
on Terraria"): it asks you before it changes worlds, and asks for a typed
word before it deletes one or disconnects players.

## 7. Plugins and mods for Minecraft

Mojang's own server takes neither. A Minecraft server can run one of two
others instead, and each server of yours chooses for itself. Why it works
this way: [ADR 0021](../adr/0021-minecraft-mods.md).

| Server | Takes | What players need |
|---|---|---|
| Vanilla | nothing | the ordinary game |
| Paper | plugins | the ordinary game |
| Fabric | mods | the ordinary game, plus the mods the list marks **Players need it too** |

You need: Minecraft ticked under **Setup**, **What to run**. The server
does not have to exist yet.

1. On the **Services** page open the Minecraft row. Under **Server and
   plugins**, press **Paper** or **Fabric**.
2. Press **Add a plugin** (or **Add a mod**). The page lists what
   [Modrinth](https://modrinth.com) has for this server and its Minecraft
   version, the most used first; type to search. Press **Add** beside
   one. What it needs to run comes with it and is marked
   **Needed by** it.
3. Press **Apply to the server**. This runs setup's part for game servers
   and restarts the server with the list; anyone playing reads in the chat
   that it restarts in 30 seconds, and is disconnected for a moment. Until then the row says **The server does not run this
   yet**.

- **Remove** takes a plugin or mod off the list, and with it what was
  only there because it needed it. What something else still needs
  cannot be removed first.
- **Check for updates** asks Modrinth for newer versions and shows them;
  nothing updates until you press **Take it**. Apply afterwards.
- **When a new Minecraft comes out**, a server stays on the one it runs
  until everything in its list has a version for the new one. The row says
  so and names what it waits for. **Check for updates** offers the move
  once it is possible and asks first: everyone who plays needs the new
  version then, and the world does not go back. To move without waiting,
  remove what it waits for and press **Check for updates** again.
- Changing between Paper and Fabric, or back to Vanilla, empties the
  list after asking: a plugin is no mod. Things only a plugin or mod put
  into a world may be gone when it is opened without it.
- **Paper changes a world for good.** The first time Paper opens a world
  it stores it its own way, and from then on only Paper opens it; the
  list of worlds marks it **Paper only**. So:
  - before you change a server to Paper, **Download** the world (section
    6) if you may ever want it on Vanilla or Fabric again. That download
    is the only way back;
  - when you change a server from Paper to Fabric or Vanilla, the world
    that runs is kept in the list and the server starts with a new world.
    Nothing is deleted. Change back to Paper and press **Run this one**
    to play the kept world again.

  Vanilla and Fabric open each other's worlds, so changing between those
  two keeps the world running. The page asks before each change that
  costs something.

What you should know before adding one:

- A plugin or mod is someone else's program. It can do what the game
  server can: change the world, read who plays. It runs inside that
  server's container and reaches the internet only as far as the server
  itself may, which is Mojang's sign-in and the places NullBill downloads
  from. A plugin that needs more, such as a Discord bridge, does not work.
- The server takes exactly the file Modrinth listed on the day you added
  it, checked by its SHA-512. A file changed later is not installed.
- A mod marked **Players need it too** must be in each player's own game
  (with Fabric installed there), in a version that fits. Tell your
  friends which; the page does not send it to them.
- Some mods for the server need mods that Modrinth marks as made for a
  player's own game. VoxyServer (distant terrain for players with Voxy)
  is one: the server needs Voxy beside it. The search finds such mods
  when you type their name and marks them **Made for players' games**;
  adding one asks first. Say yes only when a mod on your server needs
  it. For VoxyServer: add **VoxyServer**, then **Voxy** (Sodium comes
  with it), and press **Apply to the server**. Fabric runs Voxy on the
  server and leaves Sodium unused there. Each player needs Voxy, Sodium
  and VoxyServer in their own game.
  VoxyServer's settings are in `/var/lib/minecraft/config/voxyserver.json`
  and on the console (`voxyserver config list`, `voxyserver stats`). It
  turns terrain into distant views on the server, which takes CPU: give
  the server more cores under its **Size** if it lags.
- A plugin's or mod's own settings are files in the server's home
  (`/var/lib/minecraft/plugins/<name>/` for Paper, `/var/lib/minecraft/config/`
  for Fabric), not on the page. Many also take commands on the console
  (section 5).
- Not built: Forge, NeoForge, modpacks, mods from CurseForge or from a
  file of your own, and mods for Terraria or Factorio.

The agent on the page does the same when asked ("add a map plugin to
Minecraft"): it asks before it changes the list, then runs the same part
of setup.

## When a game updates

A player's game and the server must be the same version. NullBill pins
each server's file by its checksum and moves the pin to the game's newest
version within a day of its release
([how updates work](debian-upgrade.md)). Worlds are kept.

- A small step (a Factorio patch, a new Paper build) installs in the
  night and restarts the server.
- A step your players must follow waits for you: a new Minecraft version,
  any new Terraria version, a new Factorio minor version. **Updates**
  lists it as "Waits for your yes". Tell your players, then press
  **Update NullBill** and run setup.

To stay on the older version after NullBill moved on, pin it yourself.
Before you update, copy the game's `version`, `url` and `sha256` from
`src/nullbill/data/catalog.yaml` into `config.yaml` (as in
[Settings](#3-settings)):

```yaml
games:
  factorio:
    version: 2.1.25
    url: https://factorio.com/get-download/2.1.25/headless/linux64
    sha256: <the SHA-256 from the catalog>
```

Remove the lines again when your players have caught up.

A world opened by a newer server cannot go back to an older one. Copy it
out first if you are not sure.

A Minecraft server with plugins or mods (section 7): after NullBill moved
to a newer Minecraft, **Review and run** may refuse with "is not for
Minecraft ...". Press **Check for updates** in the Minecraft row and take
the newer ones, or remove what has none yet. To keep playing the older
Minecraft until a mod catches up, pin the old `version`, `url` and
`sha256` under `games.minecraft` as above, and with Paper or Fabric that
server's lines under `servers` too.

## If something is wrong

- **Setup stops at Set up the game servers** with the agreement named:
  tick **I agree to the Minecraft EULA** beside Minecraft, or untick
  Minecraft.
- **"did not answer within 600 s"**: the server was installed but did not
  come up. The end of its log, in its row on the **Services** page, says
  why (`pct exec 2025 -- journalctl -u minecraft -n 50` in Proxmox's
  shell shows more). Run setup again afterwards.
- **"did not make NAME an admin"**: the name is not a player the game's
  maker knows. Spell it as the game shows it.
- **A friend cannot connect.** Check, in this order: that the game is not
  **Off, on demand** on the **Services** page (press **Start**); their
  game's version against that page; that their Tailscale is on and
  **People** shows their device connected; that the game is ticked for
  them. Then the game's row on **Services**: whether it says **Running**.
- **A game's row says the guest did not answer**, right after **Update
  NullBill**: the server still has the tools from before. Run setup.
- **Minecraft turns everyone away as they join**, you included: the
  server cannot ask Mojang who they are. **Run the checks** names which of
  Mojang's services does not answer through the proxy.
- **The alert GameServerDown**: the server has not answered for ten
  minutes; its unit keeps restarting it. The log, as above, says why. A
  server that runs out of memory needs more (`overrides`, above).
