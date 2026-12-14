"""玩家主键迁移。调用方持有数据库事务，操作员 QQ 不属于玩家外键。"""
import secrets


def is_canonical_qq(value) -> bool:
    """QQ 号规范：ASCII 数字且无前导零。

    历史库/手工换绑可能写入 'all'、'None'、' 123'、'00123' 之类的值；
    迁移时按未绑定处理（qq_id 置空），否则真实发送者永远查不到自己。
    """
    qq = str(value or '')
    return bool(qq) and qq.isascii() and qq.isdigit() and not qq.startswith('0')


MIGRATION_IDENTITY = 'qq_player_ids_and_gift_ids_v415'
PLAYER_REFS = (
    ('players', 'player_id'), ('score_history', 'player_id'),
    ('player_items', 'player_id'), ('player_statuses', 'player_id'),
    ('prayer_daily_hits', 'player_id'), ('gift_daily_accepts', 'receiver_id'),
    ('pending_gifts', 'sender_id'), ('pending_gifts', 'receiver_id'),
    ('economy_ops', 'player_id'), ('wish_teams', 'leader_id'),
    ('wish_team_members', 'player_id'),
)


async def id_in_use(conn, group_id, target):
    """也检查历史孤行，不能把已删除玩家的资产挂到新账号。"""
    query = ' UNION ALL '.join(
        f'SELECT 1 FROM {table} WHERE group_id=?1 AND {column}=?2'
        for table, column in PLAYER_REFS
    )
    async with conn.execute(query + ' LIMIT 1', (group_id, target)) as cur:
        return await cur.fetchone() is not None


async def move_player(conn, group_id, old, new):
    for table, column in PLAYER_REFS:
        await conn.execute(
            f'UPDATE {table} SET {column}=? WHERE group_id=? AND {column}=?',
            (new, group_id, old),
        )


async def migrate_ids(conn, blocked):
    """两阶段批量改键，支持同群的旧 ID 与目标 QQ 交叉或互换。

    返回本次实际纳入迁移的玩家行数（0 表示无事可做）。
    """
    async with conn.execute('SELECT group_id, player_id, qq_id FROM players '
                            "WHERE qq_id IS NOT NULL AND qq_id <> '' AND player_id <> qq_id") as cur:
        rows = await cur.fetchall()
    moves = [(g, old, 'move:' + secrets.token_hex(16), qq)
             for g, old, qq in rows if g not in blocked]
    if not moves:
        return 0
    await conn.execute('''CREATE TEMP TABLE id_map (
        gid TEXT, old TEXT, tmp TEXT, new TEXT,
        PRIMARY KEY (gid, old), UNIQUE(gid, tmp), UNIQUE(gid, new))''')
    await conn.executemany('INSERT INTO id_map VALUES (?,?,?,?)', moves)
    for table, col in PLAYER_REFS:
        # 目标 ID 被未迁移的玩家或无主记录占用时，整群隔离，禁止自动合并。
        async with conn.execute(f'''
            SELECT DISTINCT r.group_id FROM {table} r
            JOIN id_map m ON m.gid=r.group_id AND m.new=r.{col}
            LEFT JOIN id_map src ON src.gid=r.group_id AND src.old=r.{col}
            WHERE src.old IS NULL''') as cur:
            blocked.update(row[0] for row in await cur.fetchall())
    await conn.executemany('DELETE FROM id_map WHERE gid=?', [(g,) for g in blocked])
    for src, dst in [('old', 'tmp'), ('tmp', 'new')]:
        for table, col in PLAYER_REFS:
            await conn.execute(f'''
                UPDATE {table} SET {col}=(SELECT {dst} FROM id_map
                    WHERE gid={table}.group_id AND {src}={table}.{col})
                WHERE (group_id, {col}) IN (SELECT gid, {src} FROM id_map)''')
    await conn.execute('DROP TABLE id_map')
    return len(moves)
