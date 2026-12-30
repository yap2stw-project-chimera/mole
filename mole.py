#!/usr/bin/python3
import os
import discord
from discord.ext import commands
from dotenv import load_dotenv
import pymysql.cursors
from ldap3 import Server, Connection, ALL, MODIFY_ADD, MODIFY_DELETE, MODIFY_REPLACE
from ldap3.core.exceptions import LDAPException, LDAPBindError, LDAPSocketOpenError

# ---------------- Environment ----------------
load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

MYSQL_USER = os.getenv('MYSQL_USER')
MYSQL_HOST = os.getenv('MYSQL_HOST')
MYSQL_PASSWORD = os.getenv('MYSQL_PASSWORD')
MYSQL_DATABASE = os.getenv('MYSQL_DATABASE')

LDAP_SERVER = os.getenv('LDAP_SERVER')
LDAP_USER = os.getenv('LDAP_USER')
LDAP_PASSWORD = os.getenv('LDAP_PASSWORD')
LDAP_BASE_DN = os.getenv('LDAP_BASE_DN', 'dc=awoawo,dc=org')
USER_OU_DN = f"ou=users,{LDAP_BASE_DN}"
GROUP_OU_DN = f"ou=groups,{LDAP_BASE_DN}"

NOBODY_UID = "nobody_001"
NOBODY_DN = f"uid={NOBODY_UID},{USER_OU_DN}"

POSTFIX_MEMBER_GID = int(os.getenv('POSTFIX_MEMBER_GID', '10000'))
POSTFIX_ROOT_GID   = int(os.getenv('POSTFIX_ROOT_GID', '10001'))

# ---------------- Discord Bot ----------------
intents = discord.Intents.all()
bot = commands.Bot(command_prefix='!', intents=intents)

# ---------------- MySQL Helpers ----------------
def get_database_connection():
    try:
        return pymysql.connect(
            host=MYSQL_HOST,
            user=MYSQL_USER,
            password=MYSQL_PASSWORD,
            database=MYSQL_DATABASE,
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True
        )
    except pymysql.MySQLError as e:
        print(f"❌ MySQL connection error: {e}")
        return None

def get_active_guild_configs():
    """Return a dict mapping guild_id -> config dict for all active guilds."""
    conn = get_database_connection()
    if not conn:
        return {}
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM discord_guilds WHERE is_active = 1")
            rows = cursor.fetchall()
            return {int(row['guild_id']): row for row in rows}
    finally:
        conn.close()

def get_guild_config(guild_id):
    """Fetch a single guild configuration from the DB."""
    conn = get_database_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM discord_guilds WHERE guild_id = %s AND is_active = 1", (guild_id,))
            return cursor.fetchone()
    finally:
        conn.close()

def get_user_from_db(discord_id):
    """Return dict with id, name, email from DB, or None."""
    conn = get_database_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, name, email FROM users WHERE discord_id=%s", (discord_id,))
            return cursor.fetchone()
    finally:
        conn.close()

def format_ldap_group_name(role_name, guild_cfg):
    """Format the LDAP group name using optional guild prefix."""
    prefix = (guild_cfg or {}).get('ldap_group_prefix')
    if prefix:
        return f"{prefix}_{role_name}"
    return role_name

def get_stored_roles_for_guild(discord_id, guild_id):
    """Return stored role names and their mapped LDAP group names for a specific guild."""
    conn = get_database_connection()
    if not conn:
        return {}
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT r.name, r.ldap_group_name, r.system
                FROM roles r
                JOIN user_roles ur ON r.id = ur.role_id
                JOIN users u ON u.id = ur.user_id
                WHERE u.discord_id = %s AND r.guild_id = %s
            """, (discord_id, guild_id))
            rows = cursor.fetchall()
            return {row['name']: row['ldap_group_name'] or row['name'] for row in rows}
    finally:
        conn.close()

def get_all_user_ldap_groups_in_db(discord_id):
    """Return a set of all LDAP group names this user belongs to across ALL guilds + system roles."""
    conn = get_database_connection()
    if not conn:
        return set()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT r.name, r.ldap_group_name
                FROM roles r
                JOIN user_roles ur ON r.id = ur.role_id
                JOIN users u ON u.id = ur.user_id
                WHERE u.discord_id = %s
            """, (discord_id,))
            rows = cursor.fetchall()
            return {row['ldap_group_name'] or row['name'] for row in rows}
    finally:
        conn.close()

def store_user_roles(member, guild_cfg):
    """Sync a member's roles for their specific guild into MySQL."""
    db_conn = get_database_connection()
    if not db_conn:
        return
    try:
        guild_id = member.guild.id
        current_roles = {role.name: role.id for role in member.roles if not role.is_default()}
        stored_roles = get_stored_roles_for_guild(member.id, guild_id)

        with db_conn.cursor() as cursor:
            cursor.execute("SELECT id FROM users WHERE discord_id=%s", (member.id,))
            user_row = cursor.fetchone()
            if not user_row:
                print(f"⚠ User with Discord ID {member.id} not found in database. Ignoring role sync.")
                return
            user_id = user_row['id']

            # Add or update roles for this guild
            for role_name, role_id_value in current_roles.items():
                ldap_group = format_ldap_group_name(role_name, guild_cfg)
                if role_name not in stored_roles:
                    cursor.execute(
                        """
                        INSERT INTO roles (role_id, name, guild_id, ldap_group_name)
                        VALUES (%s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE name=%s, guild_id=%s, ldap_group_name=%s
                        """,
                        (role_id_value, role_name, guild_id, ldap_group,
                         role_name, guild_id, ldap_group)
                    )
                    cursor.execute(
                        "SELECT id FROM roles WHERE role_id=%s AND guild_id=%s",
                        (role_id_value, guild_id)
                    )
                    role_row = cursor.fetchone()
                    if role_row:
                        cursor.execute(
                            "INSERT IGNORE INTO user_roles (user_id, role_id) VALUES (%s, %s)",
                            (user_id, role_row['id'])
                        )

            # Remove old roles ONLY for this guild
            for role_name in set(stored_roles.keys()) - set(current_roles.keys()):
                cursor.execute(
                    "SELECT id FROM roles WHERE name=%s AND guild_id=%s",
                    (role_name, guild_id)
                )
                role_row = cursor.fetchone()
                if role_row:
                    cursor.execute(
                        "DELETE FROM user_roles WHERE user_id=%s AND role_id=%s",
                        (user_id, role_row['id'])
                    )
    finally:
        db_conn.close()

# ---------------- LDAP Helpers ----------------
def get_ldap_connection():
    try:
        server = Server(LDAP_SERVER, get_info=ALL)
        conn = Connection(server, LDAP_USER, LDAP_PASSWORD, auto_bind=True)
        return conn
    except (LDAPBindError, LDAPSocketOpenError, LDAPException) as e:
        print(f"❌ LDAP connection error: {e}")
        return None

def get_current_groups(conn, username):
    """Return a list of LDAP groups the given username belongs to."""
    groups = []
    try:
        conn.search(
            search_base=GROUP_OU_DN,
            search_filter=f"(|(memberUid={username})(member=uid={username},{USER_OU_DN}))",
            attributes=["cn"]
        )
        for entry in conn.entries:
            groups.append(str(entry.cn))
        print(f"[DEBUG] Current LDAP groups for {username}: {groups}")
    except Exception as e:
        print(f"❌ Error fetching groups for {username}: {e}")
    return groups

def ensure_ou_structure(conn):
    """Ensure the LDAP OUs exist, raise error if fails."""
    try:
        conn.search(LDAP_BASE_DN, "(&(objectClass=organizationalUnit)(ou=users))", attributes=["ou"])
        if not conn.entries:
            if not conn.add(USER_OU_DN, ["organizationalUnit", "top"], {"ou": "users"}):
                raise Exception(f"Failed to create OU: {USER_OU_DN}")
            print(f"✅ Created OU: {USER_OU_DN}")

        conn.search(LDAP_BASE_DN, "(&(objectClass=organizationalUnit)(ou=groups))", attributes=["ou"])
        if not conn.entries:
            if not conn.add(GROUP_OU_DN, ["organizationalUnit", "top"], {"ou": "groups"}):
                raise Exception(f"Failed to create OU: {GROUP_OU_DN}")
            print(f"✅ Created OU: {GROUP_OU_DN}")
    except Exception as e:
        raise Exception(f"Error ensuring OU structure: {e}")

def ensure_nobody_user(conn):
    """Ensure the placeholder 'nobody' user exists."""
    try:
        conn.search(USER_OU_DN, f"(uid={NOBODY_UID})", attributes=["uid"])
        if not conn.entries:
            if not conn.add(NOBODY_DN, ['inetOrgPerson', 'organizationalPerson', 'person', 'top', 'chimeraPerson'], {
                'cn': 'Nobody',
                'sn': 'Placeholder',
                'givenName': 'Nobody',
                'uid': NOBODY_UID,
                'mail': 'nobody@example.com'
            }):
                raise Exception(f"Failed to create nobody user: {NOBODY_DN}")
            print(f"✅ Created nobody user: {NOBODY_DN}")
    except Exception as e:
        raise Exception(f"Error ensuring nobody user: {e}")

def ensure_user_in_ldap(conn, db_user):
    """Ensure a DB user exists in LDAP."""
    db_username = db_user['name']
    db_email = db_user['email'] or f"{db_username}@example.com"
    user_dn = f"uid={db_username},{USER_OU_DN}"

    try:
        conn.search(USER_OU_DN, f"(uid={db_username})", attributes=["uid"])
        if not conn.entries:
            if not conn.add(user_dn, [
                'inetOrgPerson', 'organizationalPerson', 'chimeraPerson', 'person', 'top'
            ], {
                'cn': db_username,
                'sn': db_username,
                'givenName': db_username,
                'uid': db_username,
                'mail': db_email
            }):
                raise Exception(f"Failed to create LDAP user: {user_dn}")
            print(f"✅ LDAP user created: {db_username}")
        else:
            print(f"[DEBUG] User already exists in LDAP: {user_dn}")
    except Exception as e:
        raise Exception(f"Error creating user {db_username}: {e}")

def ensure_groupofnames(conn, group_name):
    group_dn = f"cn={group_name},{GROUP_OU_DN}"
    conn.search(GROUP_OU_DN, f"(cn={group_name})", attributes=["member"])
    if not conn.entries:
        conn.add(group_dn, ['groupOfNames', 'top'], {'cn': group_name, 'member': [NOBODY_DN]})
    else:
        members = set(str(m) for m in getattr(conn.entries[0], "member", []))
        if NOBODY_DN not in members:
            conn.modify(group_dn, {'member': [(MODIFY_ADD, [NOBODY_DN])]})
    return group_dn

def add_user_to_group(conn, user_dn, group_name):
    ensure_groupofnames(conn, group_name)
    conn.modify(f"cn={group_name},{GROUP_OU_DN}", {'member': [(MODIFY_ADD, [user_dn])]})

def remove_user_from_group(conn, user_dn, group_name):
    group_dn = f"cn={group_name},{GROUP_OU_DN}"
    conn.modify(group_dn, {'member': [(MODIFY_DELETE, [user_dn])]})

def ensure_posix_attributes(conn, username, member_roles, uid_number=None):
    user_dn = f"uid={username},{USER_OU_DN}"
    allowed_roles = {"linux-root", "linux-member"}

    if allowed_roles & set(member_roles):
        gid = POSTFIX_ROOT_GID if "linux-root" in member_roles else POSTFIX_MEMBER_GID
        if uid_number is None:
            uid_number = 10000 + (abs(hash(username)) % 1000)

        conn.modify(user_dn, {
            'objectClass': [(MODIFY_ADD, ['posixAccount', 'shadowAccount'])],
            'uidNumber': [(MODIFY_REPLACE, [str(uid_number)])],
            'gidNumber': [(MODIFY_REPLACE, [str(gid)])],
            'homeDirectory': [(MODIFY_REPLACE, [f"/home/{username}"])],
            'loginShell': [(MODIFY_REPLACE, ['/bin/bash'])]
        })
        print(f"➕ [ADD] POSIX enabled for {username} with gid {gid} and uid {uid_number}")
    else:
        reset_posix_attributes(conn, username)

def reset_posix_attributes(conn, username):
    user_dn = f"uid={username},{USER_OU_DN}"
    try:
        conn.modify(user_dn, {
            'uidNumber': [(MODIFY_DELETE, [])],
            'gidNumber': [(MODIFY_DELETE, [])],
            'homeDirectory': [(MODIFY_DELETE, [])],
            'loginShell': [(MODIFY_DELETE, [])],
            'objectClass': [(MODIFY_DELETE, ['posixAccount', 'shadowAccount'])]
        })
        print(f"❌ [DEL] POSIX attributes removed for {username}")
    except Exception as e:
        print(f"❌ Failed to reset POSIX for {username}: {e}")

# ---------------- Cross-Guild POSIX Evaluation ----------------
def evaluate_posix_across_guilds(discord_id, guild_configs):
    """
    Check all active guilds the user belongs to so we don't strip POSIX
    just because they don't have the Linux role in one guild.
    """
    has_root = False
    has_member = False

    for guild_id, cfg in guild_configs.items():
        guild = bot.get_guild(guild_id)
        if not guild:
            continue
        member = guild.get_member(discord_id)
        if not member:
            continue
        role_ids = {r.id for r in member.roles}
        root_role_id = cfg.get('postfix_root_role_id')
        member_role_id = cfg.get('postfix_member_role_id')

        if root_role_id and int(root_role_id) in role_ids:
            has_root = True
        if member_role_id and int(member_role_id) in role_ids:
            has_member = True

    if has_root:
        return ["linux-root"]
    if has_member:
        return ["linux-member"]
    return []

# ---------------- Quota ----------------
def set_quota(discord_id, db_user=None):
    db_conn = get_database_connection()
    if not db_conn:
        return 0
    try:
        with db_conn.cursor() as cursor:
            cursor.execute("""
                SELECT MAX(r.quota) AS max_quota
                FROM roles r
                JOIN user_roles ur ON r.id = ur.role_id
                JOIN users u ON u.id = ur.user_id
                WHERE u.discord_id = %s
            """, (discord_id,))
            row = cursor.fetchone()
            quota_mb = row['max_quota'] if row and row['max_quota'] is not None else 0
    finally:
        db_conn.close()

    if not db_user:
        db_user = get_user_from_db(discord_id)
    if not db_user:
        return quota_mb

    db_username = db_user['name']
    conn = get_ldap_connection()
    if conn:
        user_dn = f"uid={db_username},{USER_OU_DN}"
        try:
            conn.modify(user_dn, {'quota': [(MODIFY_REPLACE, [f"{quota_mb}MB"])]})
            print(f"✅ LDAP quota updated for {db_username} to {quota_mb}MB")
        finally:
            conn.unbind()
    return quota_mb

# ---------------- Core Update Function ----------------
def update_user_groups(member, guild_cfg=None, all_guild_configs=None):
    if guild_cfg is None:
        guild_cfg = get_guild_config(member.guild.id)
    if not guild_cfg:
        print(f"[DEBUG] Guild {member.guild.id} not configured or inactive in DB, skipping.")
        return

    db_user = get_user_from_db(member.id)
    if not db_user:
        print(f"[DEBUG] User {member.name} not in DB, skipping Discord sync")
        return

    conn = get_ldap_connection()
    if not conn:
        return

    try:
        ensure_nobody_user(conn)
        ensure_user_in_ldap(conn, db_user)

        db_username = db_user['name']
        user_dn = f"uid={db_username},{USER_OU_DN}"

        # 1. Update DB roles for THIS guild first
        stored_before = set(get_stored_roles_for_guild(member.id, member.guild.id).values())
        store_user_roles(member, guild_cfg)

        # 2. Compute new LDAP groups for this guild
        current_ldap_groups_this_guild = {
            format_ldap_group_name(role.name, guild_cfg)
            for role in member.roles if not role.is_default()
        }

        # 3. Get ALL groups the user should still be in across ALL guilds + system roles
        all_db_ldap_groups = get_all_user_ldap_groups_in_db(member.id)

        # Remove from LDAP only if they no longer hold that LDAP group in ANY guild
        for group_name in stored_before - current_ldap_groups_this_guild:
            if group_name not in all_db_ldap_groups:
                print(f"[DEBUG] ➖ REMOVE {member.name} from LDAP group '{group_name}'")
                remove_user_from_group(conn, user_dn, group_name)

        # Add new LDAP groups from this guild
        for group_name in current_ldap_groups_this_guild - stored_before:
            print(f"[DEBUG] ➕ ADD {member.name} to LDAP group '{group_name}'")
            add_user_to_group(conn, user_dn, group_name)

        # 4. Evaluate POSIX across ALL active guilds
        if all_guild_configs is None:
            all_guild_configs = get_active_guild_configs()
        posix_roles = evaluate_posix_across_guilds(member.id, all_guild_configs)
        if posix_roles:
            ensure_posix_attributes(conn, db_username, posix_roles)
        else:
            reset_posix_attributes(conn, db_username)

    finally:
        conn.unbind()

def get_ldap_only_users():
    conn = get_database_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT u.*, r.name AS role_name, r.ldap_group_name, r.system
                FROM users u
                LEFT JOIN user_roles ur ON ur.user_id = u.id
                LEFT JOIN roles r ON r.id = ur.role_id
                WHERE u.discord_id IS NULL OR r.system=1
            """)
            rows = cursor.fetchall()
            users = {}
            for row in rows:
                user_id = row['id']
                if user_id not in users:
                    users[user_id] = {
                        'name': row['name'],
                        'email': row['email'],
                        'roles': set()
                    }
                if row['role_name']:
                    users[user_id]['roles'].add(row['ldap_group_name'] or row['role_name'])
            return list(users.values())
    finally:
        conn.close()

def sync_ldap_only_users():
    conn = get_ldap_connection()
    if not conn:
        return
    try:
        ensure_nobody_user(conn)
        for user in get_ldap_only_users():
            user_dn = f"uid={user['name']},{USER_OU_DN}"
            ensure_user_in_ldap(conn, user)
            for group_name in user['roles']:
                add_user_to_group(conn, user_dn, group_name)
    finally:
        conn.unbind()

# ---------------- Discord Events ----------------
@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")
    print("------")

    conn = get_ldap_connection()
    if not conn:
        print("❌ Could not connect to LDAP, aborting sync.")
        return

    try:
        ensure_ou_structure(conn)
        ensure_nobody_user(conn)
        sync_ldap_only_users()

        guild_configs = get_active_guild_configs()
        if not guild_configs:
            print("⚠ No active guilds found in discord_guilds table.")
            return

        for guild in bot.guilds:
            cfg = guild_configs.get(guild.id)
            if not cfg:
                print(f"[DEBUG] Skipping unconfigured guild: {guild.name} ({guild.id})")
                continue

            print(f"[DEBUG] Syncing guild: {guild.name} ({guild.id})")
            for member in guild.members:
                if member.bot:
                    continue
                update_user_groups(member, guild_cfg=cfg, all_guild_configs=guild_configs)
                set_quota(member.id)

    except Exception as e:
        print(f"❌ Error during on_ready sync: {e}")
    finally:
        conn.unbind()
        print("✅ LDAP connection closed.")

@bot.event
async def on_member_update(before, after):
    if before.roles != after.roles:
        update_user_groups(after)
        set_quota(after.id)

@bot.event
async def on_member_join(member):
    guild_cfg = get_guild_config(member.guild.id)
    if not guild_cfg:
        return

    db_user = get_user_from_db(member.id)
    unknown_role_id = guild_cfg.get('unknown_role_id')

    if (not db_user or len(member.roles) <= 1) and unknown_role_id:
        role = member.guild.get_role(int(unknown_role_id))
        if role:
            await member.add_roles(role, reason="Auto-assigned unknown user role")
            print(f"✅ Assigned fallback role to {member.name} ({member.id}) in {member.guild.name}")
        else:
            print(f"❌ Unknown role ID {unknown_role_id} not found in guild {member.guild.name}!")

    update_user_groups(member, guild_cfg=guild_cfg)
    set_quota(member.id, db_user=db_user)

# ---------------- Run Bot ----------------
bot.run(TOKEN)
