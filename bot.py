import asyncio
import io
import json
import math
import os
import random
import random as _hb_random

from PIL import Image, ImageDraw, ImageFont
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands
from apscheduler.schedulers.asyncio import AsyncIOScheduler

TOKEN = os.getenv("DISCORD_TOKEN")
TOKEN2 = os.getenv("DISCORD_TOKEN2")
CHANNEL_ID = 1561915350554247247
EXCLUDE_CHANNEL_ID = 1561915350554247242
EXCLUDE_MESSAGE_ID = 1562492446892621835

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

VOTES_FILE = "votes.json"
SCORES_FILE = "scores.json"
FILE_NAME = "tantou.json"

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

# 2つ目のBot（どこでも使えるルーレット専用）
bot2 = commands.Bot(
    command_prefix="!",
    intents=intents
)

scheduler = AsyncIOScheduler(
    timezone=ZoneInfo("Asia/Tokyo")
)

# 同時投票で votes.json / scores.json が壊れないようにするロック
_votes_lock = asyncio.Lock()
_scores_lock = asyncio.Lock()


# ---------- JSON の読み書き（共通・安全版） ----------

def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as error:
        print(f"{path} の読み込みに失敗しました: {error}")
        return default
    return data if isinstance(data, dict) else default


def _save_json(path, data):
    # 書き込み途中で落ちても元ファイルが壊れないよう、一時ファイル経由で保存する
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_data():
    data = _load_json(FILE_NAME, {})

    # 古い tantou.json にも自動対応
    data.setdefault("current_index", -1)
    data.setdefault("current_member_id", None)
    data.setdefault("member_order", [])
    # 投票の受付状態（再起動後もボタンが生きるように保存する）
    data.setdefault("vote_active", False)
    data.setdefault("vote_target_id", None)
    # 次週の担当の選択: "change"（次の人に変更）/ "keep"（同じ人を続ける）/ None（未選択）
    # 土曜 23:00〜日曜 23:00 の間に管理者が選ぶ。未選択の場合は「keep」と同じ扱い。
    data.setdefault("next_action", None)
    data.setdefault("next_decided_by", None)
    return data


def save_data(data):
    _save_json(FILE_NAME, data)


def load_votes():
    votes = _load_json(VOTES_FILE, {})
    # 値が数値でないゴミが入っていたら除外する
    return {
        str(user_id): int(score)
        for user_id, score in votes.items()
        if isinstance(score, (int, float))
    }


def save_votes(data):
    _save_json(VOTES_FILE, data)


def load_scores():
    """scores.json を正規化して返す。

    正式な形:
        {"123": {"name": "名前", "total": 12.5, "count": 3,
                 "history": [4.0, 4.5, 4.0]}}
    total / count は週平均の合計と回数、history は週ごとの平均点の履歴。
    旧形式（history なし）もそのまま読める。history が無い場合は
    profile 側で total / count から平均だけを出す。
    """
    raw = _load_json(SCORES_FILE, {})
    scores = {}

    for user_id, entry in raw.items():
        # 万が一リスト形式の古いデータが混ざっていた場合の救済
        if isinstance(entry, list):
            history = [float(x) for x in entry if isinstance(x, (int, float))]
            scores[str(user_id)] = {
                "name": str(user_id),
                "total": round(sum(history), 2),
                "count": len(history),
                "history": history,
            }
            continue

        if not isinstance(entry, dict):
            continue

        history = entry.get("history") or []
        history = [float(x) for x in history if isinstance(x, (int, float))]
        count = int(entry.get("count") or len(history) or 0)
        total = float(entry.get("total") or (sum(history) if history else 0))

        scores[str(user_id)] = {
            "name": str(entry.get("name") or user_id),
            "total": total,
            "count": count,
            "history": history,
        }

    return scores


def save_scores(data):
    _save_json(SCORES_FILE, data)


# ---------- 通知チャンネル / サーバーの取得 ----------

async def get_announce_channel():
    """CHANNEL_ID からチャンネルを取る。bot.guilds[0] 決め打ちはしない。

    チャンネルが取れれば、そこから guild も分かるので
    複数サーバーに入っていても間違えない。
    """
    channel = bot.get_channel(CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(CHANNEL_ID)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
            print(f"通知チャンネルの取得に失敗しました: {error}")
            return None
    return channel


# ---------- 投票ビュー（再起動後も使える永続ビュー） ----------

class RatingView(discord.ui.View):

    def __init__(self, target_id):
        super().__init__(timeout=None)
        self.target_id = target_id

    async def save_vote(self, interaction, score):
        data = load_data()

        # 受付期間外・対象が違う古いボタンを弾く
        if not data.get("vote_active"):
            await interaction.response.send_message(
                "❌ この投票は受付期間外です。",
                ephemeral=True
            )
            return

        target_id = data.get("vote_target_id") or self.target_id

        if interaction.user.id == target_id:
            await interaction.response.send_message(
                "❌ 担当者本人は投票できません。",
                ephemeral=True
            )
            return

        async with _votes_lock:
            votes = load_votes()
            votes[str(interaction.user.id)] = score
            save_votes(votes)

        await interaction.response.send_message(
            f"✅ 評価を {score} に設定しました。",
            ephemeral=True
        )

    @discord.ui.button(
        label="⭐1",
        style=discord.ButtonStyle.secondary,
        custom_id="rating_1"
    )
    async def rate1(self, interaction, button):
        await self.save_vote(interaction, 1)

    @discord.ui.button(
        label="⭐2",
        style=discord.ButtonStyle.secondary,
        custom_id="rating_2"
    )
    async def rate2(self, interaction, button):
        await self.save_vote(interaction, 2)

    @discord.ui.button(
        label="⭐3",
        style=discord.ButtonStyle.primary,
        custom_id="rating_3"
    )
    async def rate3(self, interaction, button):
        await self.save_vote(interaction, 3)

    @discord.ui.button(
        label="⭐4",
        style=discord.ButtonStyle.success,
        custom_id="rating_4"
    )
    async def rate4(self, interaction, button):
        await self.save_vote(interaction, 4)

    @discord.ui.button(
        label="⭐5",
        style=discord.ButtonStyle.danger,
        custom_id="rating_5"
    )
    async def rate5(self, interaction, button):
        await self.save_vote(interaction, 5)


def _next_in_list(members, current_id):
    """候補リスト上で current_id の次の人を返す。状態は変えない（プレビュー用）。"""
    if not members:
        return None
    current_position = -1
    for index, member in enumerate(members):
        if member.id == current_id:
            current_position = index
            break
    return members[(current_position + 1) % len(members)]


class NextTantouView(discord.ui.View):
    """次週の担当を「変更する / 同じ人を続ける」から選ぶボタン。

    土曜 23:00 に start_vote と一緒に送られ、日曜 23:00 の締め切りまで
    管理者が何度でも選び直せる。勝手に担当は変わらない。
    """

    def __init__(self):
        super().__init__(timeout=None)

    async def _save_choice(self, interaction, action):
        # 管理者のみが選べる（誰でも押せると荒らされるため）
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ 担当の変更 / 継続を選べるのは管理者のみです。",
                ephemeral=True
            )
            return

        data = load_data()
        if not data.get("vote_active"):
            await interaction.response.send_message(
                "❌ 今は担当の選択期間ではありません。"
                "（土曜 23:00〜日曜 23:00）",
                ephemeral=True
            )
            return

        data["next_action"] = action
        data["next_decided_by"] = interaction.user.id
        save_data(data)

        guild = interaction.guild
        current = None
        if guild is not None and data.get("current_member_id") is not None:
            current = guild.get_member(data["current_member_id"])
        current_text = current.mention if current is not None else "不明なメンバー"

        if action == "change":
            members = await get_valid_members(guild)
            next_member = _next_in_list(members, data.get("current_member_id"))
            next_text = (
                next_member.display_name if next_member is not None else "候補なし"
            )
            choice_text = f"🔁 次の担当に変更します（次は {next_text} さん）"
        else:
            choice_text = "⏸️ 同じ担当を続けます"

        await interaction.response.edit_message(
            content=(
                "📋 次週の担当について\n\n"
                f"現在の担当: {current_text}\n"
                f"選択: {choice_text}\n"
                f"（{interaction.user.display_name} さんが選択）\n\n"
                "日曜 23:00 の締め切りまで変更できます。"
            ),
            view=self
        )

    @discord.ui.button(
        label="🔁 次の担当に変更",
        style=discord.ButtonStyle.primary,
        custom_id="next_tantou_change"
    )
    async def change_button(self, interaction, button):
        await self._save_choice(interaction, "change")

    @discord.ui.button(
        label="⏸️ 同じ担当を続ける",
        style=discord.ButtonStyle.secondary,
        custom_id="next_tantou_keep"
    )
    async def keep_button(self, interaction, button):
        await self._save_choice(interaction, "keep")


async def send_next_choice(channel, guild):
    """土曜 23:00 に、次週の担当の選択肢を送る。担当はここでは変えない。"""
    data = load_data()
    data["next_action"] = None
    data["next_decided_by"] = None
    save_data(data)

    current_id = data.get("current_member_id")
    current = guild.get_member(current_id) if current_id is not None else None
    members = await get_valid_members(guild)
    next_member = _next_in_list(members, current_id)

    current_text = current.mention if current is not None else "不明なメンバー"
    next_text = (
        next_member.display_name if next_member is not None else "候補なし"
    )

    await channel.send(
        "📋 次週の担当について\n\n"
        f"現在の担当: {current_text}\n"
        f"変更する場合の次の担当: {next_text}\n\n"
        "土曜 23:00〜日曜 23:00 の間に、管理者が下のボタンで選んでください。\n"
        "・🔁 次の担当に変更\n"
        "・⏸️ 同じ担当を続ける\n"
        "選択がない場合は、同じ担当が続きます。",
        view=NextTantouView()
    )


async def start_vote():
    """土曜 23:00 に投票を開始する。成功したら True を返す。"""
    channel = await get_announce_channel()
    if channel is None:
        print("チャンネル取得失敗")
        return False

    guild = channel.guild
    data = load_data()
    target_id = data.get("current_member_id")

    if target_id is None:
        print("投票対象の担当者が決まっていません")
        return False

    # すでに同じ対象の投票が受付中なら、二重に開始して票を消さない
    if data.get("vote_active") and data.get("vote_target_id") == target_id:
        print("投票はすでに受付中です")
        return False

    member = guild.get_member(target_id)
    if member is None:
        print(f"投票対象のメンバーが見つかりません: {target_id}")
        return False

    async with _votes_lock:
        save_votes({})

    data["vote_active"] = True
    data["vote_target_id"] = target_id
    save_data(data)

    await channel.send(
        f"📊 {member.mention} さんの授業評価です。\n"
        "1～5で評価してください。",
        view=RatingView(target_id)
    )

    # 投票と同時に、次週の担当の選択肢も送る。担当はここでは変えない
    await send_next_choice(channel, guild)
    return True


async def finish_vote():
    """日曜 23:00 に投票を締め切り、結果と次の担当者を伝える。

    次の担当は勝手に変えない。土曜 23:00〜日曜 23:00 に管理者が
    選んだ内容（next_action）に従うだけ。
    - "change": 次の人に切り替える
    - "keep" / 未選択: 同じ担当が続く
    土曜 11:00 の weekly_member は切り替えずに再通知だけする。
    """
    channel = await get_announce_channel()
    if channel is None:
        print("チャンネル取得失敗")
        return False

    guild = channel.guild
    data = load_data()
    target_id = data.get("current_member_id")

    if target_id is None:
        print("投票対象の担当者が決まっていません")
        return False

    member = guild.get_member(target_id)
    display_name = member.display_name if member is not None else "不明なメンバー"

    async with _votes_lock:
        votes = load_votes()

    if len(votes) == 0:
        await channel.send(
            f"{display_name} さん\n"
            "投票がありませんでした。"
        )
    else:
        average = round(sum(votes.values()) / len(votes), 2)

        async with _scores_lock:
            scores = load_scores()
            entry = scores.get(str(target_id), {
                "name": display_name,
                "total": 0,
                "count": 0,
                "history": [],
            })
            entry["name"] = display_name
            entry["total"] = round(float(entry.get("total") or 0) + average, 2)
            entry["count"] = int(entry.get("count") or 0) + 1
            entry.setdefault("history", []).append(average)
            scores[str(target_id)] = entry
            save_scores(scores)

        await channel.send(
            f"📊 {display_name} さんの評価\n"
            f"平均点: {average}/5\n"
            f"投票数: {len(votes)}"
        )

    # 投票を締め切る（2 回集計されないようにここで必ずクリアする）
    async with _votes_lock:
        save_votes({})
    data = load_data()
    next_action = data.get("next_action")
    data["vote_active"] = False
    data["vote_target_id"] = None
    data["next_action"] = None
    data["next_decided_by"] = None
    save_data(data)

    # 土曜 23:00 に選ばれた内容に従って、次の担当を決める。勝手に変えない
    if next_action == "change":
        selected = await update_member(guild)
        if selected is None:
            await channel.send("次の担当候補がいません。")
            return True

        await channel.send(
            f"📢 次週の担当は {selected.mention} さんです！\n"
            "土曜 11:00 にも改めてお知らせします。"
        )
        return True

    # "keep" の場合も、選択がなかった場合も、同じ担当が続く
    reason = "選択されたため" if next_action == "keep" else "選択がなかったため"
    if member is not None:
        await channel.send(
            f"📢 次週も {member.mention} さんが担当です！"
            f"（{reason}、担当は変わりません）\n"
            "土曜 11:00 にも改めてお知らせします。"
        )
    else:
        await channel.send(
            "次週の担当が決まりませんでした。管理者が `!skip` で担当を変更できます。"
        )
    return True


@bot.command()
async def ranking(ctx):
    scores = load_scores()

    if len(scores) == 0:
        await ctx.send("まだ評価がありません。")
        return

    ranking_list = []
    for user in scores.values():
        count = int(user.get("count") or 0)
        if count <= 0:
            continue
        avg = round(float(user.get("total") or 0) / count, 2)
        ranking_list.append((user.get("name", "不明"), avg))

    if not ranking_list:
        await ctx.send("まだ評価がありません。")
        return

    ranking_list.sort(key=lambda x: x[1], reverse=True)

    text = "🏆 評価ランキング\n\n"
    for i, (name, score) in enumerate(ranking_list, start=1):
        text += f"{i}位 {name} : {score}\n"

    await ctx.send(text)


async def get_excluded_users(guild):
    channel = guild.get_channel(EXCLUDE_CHANNEL_ID)

    if channel is None:
        try:
            channel = await bot.fetch_channel(EXCLUDE_CHANNEL_ID)
        except discord.NotFound:
            print("除外設定のチャンネルが見つかりません。")
            return set()
        except discord.Forbidden:
            print("除外設定のチャンネルを見る権限がありません。")
            return set()
        except discord.HTTPException as error:
            print(f"チャンネルの取得に失敗しました: {error}")
            return set()

    try:
        message = await channel.fetch_message(EXCLUDE_MESSAGE_ID)
    except discord.NotFound:
        print("除外設定メッセージが見つかりません。")
        return set()
    except discord.Forbidden:
        print("除外設定メッセージを読む権限がありません。")
        return set()
    except discord.HTTPException as error:
        print(f"除外設定メッセージの取得に失敗しました: {error}")
        return set()

    excluded_users = set()
    for reaction in message.reactions:
        if str(reaction.emoji) != "✅":
            continue

        async for user in reaction.users():
            if not user.bot:
                excluded_users.add(user.id)

    return excluded_users


async def get_valid_members(guild):
    excluded_ids = await get_excluded_users(guild)
    data = load_data()

    ordered_members = []
    registered_ids = set()

    # 設定された順番で追加
    for member_id in data["member_order"]:
        try:
            member = guild.get_member(int(member_id))
        except (TypeError, ValueError):
            continue

        if member is None:
            continue
        if member.bot:
            continue
        if member.id in excluded_ids:
            continue

        ordered_members.append(member)
        registered_ids.add(member.id)

    # 順番に未登録のメンバーは最後に追加
    for member in guild.members:
        if member.bot:
            continue
        if member.id in excluded_ids:
            continue
        if member.id in registered_ids:
            continue

        ordered_members.append(member)

    return ordered_members


async def update_member(guild):
    members = await get_valid_members(guild)

    if not members:
        return None

    data = load_data()
    current_member_id = data.get("current_member_id")

    current_position = -1
    # 現在の担当者が候補内にいる場合
    for index, member in enumerate(members):
        if member.id == current_member_id:
            current_position = index
            break

    next_position = (current_position + 1) % len(members)
    selected = members[next_position]

    data["current_index"] = next_position
    data["current_member_id"] = selected.id
    save_data(data)

    return selected


async def weekly_member():
    """土曜 11:00 のお知らせ。担当の切り替えはしない。

    切り替えは日曜 23:00 の finish_vote で済んでいるので、
    ここで進めると 1 人飛ばしてしまう。
    担当がまだ誰も決まっていない初回だけ進める。
    """
    channel = await get_announce_channel()
    if channel is None:
        print("チャンネル取得失敗")
        return False

    guild = channel.guild
    data = load_data()
    current_id = data.get("current_member_id")

    if current_id is None:
        selected = await update_member(guild)
        if selected is None:
            return False
        await channel.send(
            f"📢 今週の担当は {selected.mention} さんです！"
        )
        return True

    member = guild.get_member(current_id)
    if member is None:
        selected = await update_member(guild)
        if selected is None:
            return False
        await channel.send(
            f"📢 今週の担当は {selected.mention} さんです！"
        )
        return True

    await channel.send(
        f"📢 今週の担当は {member.mention} さんです！"
    )
    return True


async def show_current_tantou(ctx):
    """現在の担当を表示するだけ。ローテーションは進めない。"""
    data = load_data()

    if data["current_member_id"] is None:
        await ctx.send("まだ担当者が決まっていません。")
        return

    member = ctx.guild.get_member(data["current_member_id"])
    if member is None:
        await ctx.send("担当者が見つかりません。")
        return

    await ctx.send(
        f"📢 現在の担当は {member.display_name} さんです！"
    )


@bot.event
async def on_ready():
    print(f"ログイン: {bot.user}")
    print(datetime.now(ZoneInfo("Asia/Tokyo")))

    # 再起動後も、受付中の投票ボタンと担当選択ボタンが押せるように復旧する
    data = load_data()
    if data.get("vote_active") and data.get("vote_target_id") is not None:
        bot.add_view(RatingView(data["vote_target_id"]))
        bot.add_view(NextTantouView())
        print("投票ビューを復旧しました")

    if scheduler.running:
        return

    scheduler.add_job(
        weekly_member,
        trigger="cron",
        day_of_week="sat",
        hour=11,
        minute=0,
        id="weekly_member",
        replace_existing=True
    )

    scheduler.add_job(
        start_vote,
        trigger="cron",
        day_of_week="sat",
        hour=23,
        minute=0,
        id="start_vote",
        replace_existing=True
    )

    scheduler.add_job(
        finish_vote,
        trigger="cron",
        day_of_week="sun",
        hour=23,
        minute=0,
        id="finish_vote",
        replace_existing=True
    )

    scheduler.start()
    print("Scheduler Started (JST)")


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # コマンドには「すぎ」反応をしない
    if message.content.startswith("!"):
        await bot.process_commands(message)
        return

    text = message.content

    if "すぎ" in text:
        before = text.split("すぎ")[0].strip()
        # 「すぎ」だけ・長すぎる文には反応しない
        if before:
            await message.channel.send(f"お前{before}スギ")
    elif "過ぎ" in text:
        before = text.split("過ぎ")[0].strip()
        if before:
            await message.channel.send(f"お前{before}スギ")

    await bot.process_commands(message)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ このコマンドは管理者のみ使用できます。")
        return
    if isinstance(error, commands.MemberNotFound):
        await ctx.send(
            "❌ メンバーが見つかりませんでした。\n"
            "名前ではなくメンションで指定してください。"
        )
        return
    if isinstance(error, commands.BadArgument):
        await ctx.send("❌ 引数の指定が正しくありません。")
        return

    print(f"コマンドエラー ({ctx.command}): {error}")
    await ctx.send("❌ コマンドの実行中にエラーが発生しました。")


@bot.command()
async def tantou(ctx):
    await show_current_tantou(ctx)


def _roulette_font(size):
    """日本語が描けるフォントを探す。

    最優先は bot.py と同じフォルダに置いた roulette_font.ttf。
    環境のフォントに頼らないので、これが一番確実。
    見つからなければ OS のフォントを探し、それも無ければ警告を出す
    （load_default は日本語が出ず、文字も小さい）。
    """
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base_dir, "roulette_font.ttf"),
        os.path.join(base_dir, "roulette_font.otf"),
        os.path.join(base_dir, "roulette_font.ttc"),
        "C:/Windows/Fonts/YuGothB.ttc",
        "C:/Windows/Fonts/YuGothM.ttc",
        "C:/Windows/Fonts/meiryob.ttc",
        "C:/Windows/Fonts/meiryo.ttc",
        "C:/Windows/Fonts/msgothic.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, size)
                print(f"ルーレット用フォント: {path}")
                return font
            except OSError:
                continue

    print("⚠️ 日本語フォントが見つかりません。bot.py と同じフォルダに roulette_font.ttf を置いてください。")
    return ImageFont.load_default()


def make_roulette_gif(names, selected_index, is_fakeout=None):
    """名前が縦にスクロールして、selected_index の名前で止まるGIFを作る。

    送信は1回だけ。再生は見る側のアプリがやるので、編集よりずっと滑らか。
    ループ再生される前提で、最後に止まった状態を長めに見せる。
    is_fakeout が None なら、確率で「Aかと思いきやB」演出になる。
    """
    if is_fakeout is None:
        is_fakeout = random.random() < 0.1

    width, height = 600, 360
    row_h = 84
    center_y = height // 2
    font = _roulette_font(56)
    bg = (43, 45, 49)

    def draw_frame(pos):
        img = Image.new("RGB", (width, height), bg)
        draw = ImageDraw.Draw(img)

        # 中央の行のハイライト
        draw.rounded_rectangle(
            [40, center_y - row_h // 2, width - 40, center_y + row_h // 2],
            radius=12,
            outline=(255, 255, 255),
            width=3,
        )

        base = math.floor(pos)
        frac = pos - base
        for k in range(-2, 3):
            name = names[(base + k) % len(names)]
            offset = k - frac
            y = center_y + offset * row_h
            # 中央から遠い名前ほど暗くする
            brightness = max(0.3, 1 - abs(offset) * 0.32)
            fill = tuple(int(255 * brightness) for _ in range(3))
            bbox = draw.textbbox((0, 0), name, font=font)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
            draw.text(
                ((width - text_w) / 2, y - text_h / 2 - bbox[1]),
                name,
                font=font,
                fill=fill,
            )

        return img

    # 本命の位置。フェイクありなら、まず手前の人で止まったように見せる
    end_pos = len(names) * 2 + selected_index
    spin_target = end_pos - 1 if is_fakeout else end_pos
    frame_count = 40

    frames = []
    durations = []

    for i in range(frame_count):
        p = i / (frame_count - 1)
        eased = 1 - (1 - p) ** 3  # 最初速く、だんだん遅く
        frames.append(draw_frame(spin_target * eased))
        durations.append(50)

    if is_fakeout:
        # Aで止まったと思わせる間（0.7秒）
        frames.append(frames[-1].copy())
        durations.append(700)

        # 本命Bの名前が枠の右端からスライドしてきて、Aを左へ押し出す。
        # 名前は枠の内側だけで描く（はみ出した部分は切り取る）ので、
        # 最初のフレームからBが右端に少し見えて、入ってくるのが分かる。
        fake_name = names[(selected_index - 1) % len(names)]
        true_name = names[selected_index]
        slide_count = 12
        slide_dist = 430
        for j in range(1, slide_count + 1):
            if j == slide_count:
                # 最後は通常の「Bが中央」の画面にして、上下の名前も揃える
                frames.append(draw_frame(end_pos))
                durations.append(70)
                break

            p = j / slide_count
            eased = p * p * (3 - 2 * p)  # 滑らかに加速して減速する
            slide = eased * slide_dist

            img = draw_frame(spin_target)
            draw = ImageDraw.Draw(img)

            # 中央の行の中身を消す
            draw.rectangle(
                [43, center_y - row_h // 2 + 3,
                 width - 43, center_y + row_h // 2 - 3],
                fill=bg,
            )

            # 名前だけを透明な帯に描いて、枠の内側の範囲だけ貼る
            band = Image.new("RGBA", (width, row_h), (0, 0, 0, 0))
            band_draw = ImageDraw.Draw(band)
            for name, cx in (
                (fake_name, width / 2 - slide),
                (true_name, width / 2 + slide_dist - slide),
            ):
                bbox = band_draw.textbbox((0, 0), name, font=font)
                text_w = bbox[2] - bbox[0]
                text_h = bbox[3] - bbox[1]
                band_draw.text(
                    (cx - text_w / 2, row_h / 2 - text_h / 2 - bbox[1]),
                    name,
                    font=font,
                    fill=(255, 255, 255, 255),
                )
            band = band.crop((43, 0, width - 43, row_h))
            img.paste(band, (43, center_y - row_h // 2), band)

            frames.append(img)
            durations.append(70)

    # --- 止まった時のエフェクト ---
    # 中央の行が金色に光り、名前が大きくなって、紙吹雪が舞う。
    # 最後の1枚はそのまま長く見せる（当たった人が一目で分かるように）。
    base_img = frames[-1].copy()
    selected_name = names[selected_index]
    font_big = _roulette_font(68)
    font_normal = _roulette_font(56)
    rng = random.Random(12345)

    effect_frames = []
    for i in range(6):
        img = base_img.copy()
        draw = ImageDraw.Draw(img)

        # 中央の行を金色で塗る（明るさを交互に変えてフラッシュさせる）
        gold = (255, 190, 0) if i % 2 == 0 else (255, 225, 130)
        draw.rounded_rectangle(
            [40, center_y - row_h // 2, width - 40, center_y + row_h // 2],
            radius=12,
            fill=gold,
        )

        # 紙吹雪
        for _ in range(24):
            x = rng.randrange(width)
            y = rng.randrange(height)
            r = rng.randrange(2, 6)
            color = rng.choice([
                (255, 255, 255), (255, 190, 0),
                (120, 200, 255), (255, 120, 180),
            ])
            draw.ellipse([x - r, y - r, x + r, y + r], fill=color)

        # 両側から名前を指す三角
        draw.polygon(
            [(14, center_y - 14), (14, center_y + 14), (36, center_y)],
            fill=(255, 255, 255),
        )
        draw.polygon(
            [(width - 14, center_y - 14), (width - 14, center_y + 14),
             (width - 36, center_y)],
            fill=(255, 255, 255),
        )

        # 名前を金色の上に濃い色で描き直す（大きい／通常を交互にして弾ませる）
        effect_font = font_big if i % 2 == 0 else font_normal
        bbox = draw.textbbox((0, 0), selected_name, font=effect_font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        draw.text(
            ((width - text_w) / 2, center_y - text_h / 2 - bbox[1]),
            selected_name,
            font=effect_font,
            fill=(50, 35, 0),
        )

        effect_frames.append(img)

    frames.extend(effect_frames)
    durations.extend([150] * (len(effect_frames) - 1) + [2000])

    buffer = io.BytesIO()
    frames[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
    )
    buffer.seek(0)
    return buffer


@bot.command()
async def roulette(ctx):
    """ランダムなメンバーの名前を、GIFの回転演出で出すだけ。

    担当・投票・保存は一切しない。GIFを1回送るだけで、編集はしない。
    """
    members = await get_valid_members(ctx.guild)

    if not members:
        await ctx.send("候補がいません。")
        return

    if len(members) == 1:
        await ctx.send(members[0].display_name)
        return

    selected_index = random.randrange(len(members))
    buffer = make_roulette_gif(
        [member.display_name for member in members],
        selected_index,
    )
    await ctx.send(file=discord.File(buffer, filename="roulette.gif"))


@bot2.command(name="roulette")
async def roulette2(ctx):
    """（2つ目のBot用）そのサーバーのメンバー全員からランダムに1人。

    データ保存は一切しないので、どのサーバーでもそのまま使える。
    """
    if ctx.guild is None:
        await ctx.send("サーバーの中で使ってね。")
        return

    members = [member for member in ctx.guild.members if not member.bot]

    if not members:
        await ctx.send("候補がいません。")
        return

    if len(members) == 1:
        await ctx.send(members[0].display_name)
        return

    selected_index = random.randrange(len(members))
    buffer = make_roulette_gif(
        [member.display_name for member in members],
        selected_index,
    )
    await ctx.send(file=discord.File(buffer, filename="roulette.gif"))


@bot.command()
async def next(ctx):
    members = await get_valid_members(ctx.guild)

    if len(members) == 0:
        await ctx.send("担当候補がいません。")
        return

    data = load_data()
    current_id = data.get("current_member_id")

    # 保存済みの current_index ではなく、今の候補リスト上の位置から次を決める
    # （除外・順番変更で index がずれても正しい人を出すため）
    next_member = _next_in_list(members, current_id)
    await ctx.send(
        f"📅 次回の担当は {next_member.display_name} さんです！"
    )


@bot.command()
async def tadokoro(ctx):
    if not os.path.exists("tadokoro.jpeg"):
        await ctx.send("❌ tadokoro.jpeg が見つかりません。")
        return
    try:
        await ctx.send(file=discord.File("tadokoro.jpeg"))
    except discord.HTTPException as error:
        await ctx.send(f"❌ 画像の送信に失敗しました。\n`{error}`")


@bot.command()
async def today(ctx):
    # 表示だけ。以前のように担当を進めない
    await show_current_tantou(ctx)


@bot.command()
@commands.has_permissions(administrator=True)
async def vote(ctx):
    # 管理者のみ。受付中の投票を上書きして票を消すこともない
    data = load_data()
    if data.get("vote_active"):
        await ctx.send("❌ 投票はすでに受付中です。")
        return

    started = await start_vote()
    if started:
        await ctx.send("✅ 投票を開始しました。")
    else:
        await ctx.send("❌ 投票を開始できませんでした。担当者が決まっているか確認してください。")


@bot.command()
@commands.has_permissions(administrator=True)
async def tantouchoice(ctx):
    """担当の選択メッセージをもう一度送る（土曜 23:00 の分を見逃した時用）。"""
    data = load_data()
    if not data.get("vote_active"):
        await ctx.send(
            "❌ 今は担当の選択期間ではありません。"
            "（土曜 23:00〜日曜 23:00）"
        )
        return

    channel = await get_announce_channel()
    if channel is None:
        await ctx.send("❌ 通知チャンネルが取得できませんでした。")
        return

    # 選択をリセットせず、メッセージだけ再送する（決まっている選択は残す）
    current_id = data.get("current_member_id")
    current = ctx.guild.get_member(current_id) if current_id is not None else None
    members = await get_valid_members(ctx.guild)
    next_member = _next_in_list(members, current_id)
    current_text = current.mention if current is not None else "不明なメンバー"
    next_text = next_member.display_name if next_member is not None else "候補なし"
    await channel.send(
        "📋 次週の担当について\n\n"
        f"現在の担当: {current_text}\n"
        f"変更する場合の次の担当: {next_text}\n\n"
        "日曜 23:00 の締め切りまでに、管理者が下のボタンで選んでください。\n"
        "・🔁 次の担当に変更\n"
        "・⏸️ 同じ担当を続ける\n"
        "選択がない場合は、同じ担当が続きます。",
        view=NextTantouView()
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def skip(ctx):
    selected = await update_member(ctx.guild)

    if selected is None:
        await ctx.send("担当候補がいません。")
        return

    # 対象が変わるので、進行中の投票と次週の担当の選択は無効にする
    data = load_data()
    data["vote_active"] = False
    data["vote_target_id"] = None
    data["next_action"] = None
    data["next_decided_by"] = None
    save_data(data)
    async with _votes_lock:
        save_votes({})

    await ctx.send(
        f"⏭️ 担当を変更しました！\n新しい担当は {selected.mention} さんです！"
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def exclude(ctx):
    try:
        channel = await bot.fetch_channel(EXCLUDE_CHANNEL_ID)
        message = await channel.fetch_message(EXCLUDE_MESSAGE_ID)
        await ctx.send(
            "✅ 除外設定メッセージはこちらです。\n"
            f"{message.jump_url}"
        )
    except discord.NotFound:
        await ctx.send(
            "❌ 除外設定メッセージが見つかりません。\n"
            "チャンネルIDとメッセージIDを確認してください。"
        )
    except discord.Forbidden:
        await ctx.send(
            "❌ Botに除外設定メッセージを見る権限がありません。"
        )
    except discord.HTTPException as error:
        await ctx.send(
            "❌ メッセージの取得中にエラーが発生しました。\n"
            f"`{error}`"
        )


@bot.command()
async def excluded(ctx):
    excluded_ids = await get_excluded_users(ctx.guild)

    if len(excluded_ids) == 0:
        await ctx.send("✅で除外されているメンバーはいません。")
        return

    names = []
    for user_id in excluded_ids:
        member = ctx.guild.get_member(user_id)
        if member:
            names.append(member.display_name)

    if len(names) == 0:
        await ctx.send("✅で除外されているメンバーはいません。")
        return

    await ctx.send(
        "🚫 除外中のメンバー\n" +
        "\n".join(f"・{name}" for name in names)
    )


@bot.command()
async def profile(ctx, member: discord.Member = None):
    # メンションがなければ、コマンドを使った本人を表示
    if member is None:
        member = ctx.author

    scores = load_scores()
    member_id = str(member.id)

    # scores.json は {"name", "total", "count", "history"} の辞書形式。
    # 以前の profile はリスト形式を想定していて必ず落ちていたので、
    # ここでは辞書形式に合わせて計算する。
    if member_id not in scores:
        await ctx.send(
            f"📭 {member.display_name} さんには、"
            "まだ授業評価の記録がありません。"
        )
        return

    entry = scores[member_id]
    count = int(entry.get("count") or 0)
    if count <= 0:
        await ctx.send(
            f"📭 {member.display_name} さんには、"
            "まだ授業評価の記録がありません。"
        )
        return

    total = float(entry.get("total") or 0)
    average_score = round(total / count, 2)
    history = [float(x) for x in (entry.get("history") or [])]

    if history:
        highest_score = max(history)
        lowest_score = min(history)
        latest_score = history[-1]
        evaluation_count = len(history)
        recent_scores = history[-5:]
        recent_text = "\n".join(
            f"{index}. {score:.2f}"
            for index, score in enumerate(reversed(recent_scores), start=1)
        )
        if len(history) >= 2:
            score_change = history[-1] - history[-2]
            if score_change > 0:
                change_text = f"📈 +{score_change:.2f}"
            elif score_change < 0:
                change_text = f"📉 {score_change:.2f}"
            else:
                change_text = "➡️ 変化なし"
        else:
            change_text = "初回のため比較なし"
    else:
        # 旧データ（history なし）の場合：平均だけが分かる
        highest_score = average_score
        lowest_score = average_score
        latest_score = average_score
        evaluation_count = count
        recent_text = "履歴がありません（旧データ）"
        change_text = "履歴がないため比較なし"

    # 全員の平均点を計算してランキングを作る
    ranking_data = []
    for user_id, score_entry in scores.items():
        user_count = int(score_entry.get("count") or 0)
        if user_count <= 0:
            continue
        user_average = round(
            float(score_entry.get("total") or 0) / user_count, 2
        )
        ranking_data.append({
            "user_id": user_id,
            "average": user_average
        })

    ranking_data.sort(key=lambda item: item["average"], reverse=True)

    rank = None
    for index, item in enumerate(ranking_data, start=1):
        if item["user_id"] == member_id:
            rank = index
            break

    if rank == 1:
        rank_text = "🥇 1位"
    elif rank == 2:
        rank_text = "🥈 2位"
    elif rank == 3:
        rank_text = "🥉 3位"
    elif rank is None:
        rank_text = "圏外"
    else:
        rank_text = f"🏆 {rank}位"

    embed = discord.Embed(
        title=f"👤 {member.display_name} さんの授業プロフィール",
        color=discord.Color.blue()
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="現在順位", value=rank_text, inline=True)
    embed.add_field(name="総合平均", value=f"⭐ {average_score:.2f} / 5.00", inline=True)
    embed.add_field(name="評価された回数", value=f"📚 {evaluation_count}回", inline=True)
    embed.add_field(name="最高評価", value=f"🚀 {highest_score:.2f}", inline=True)
    embed.add_field(name="最低評価", value=f"🔻 {lowest_score:.2f}", inline=True)
    embed.add_field(name="前回評価", value=f"🕒 {latest_score:.2f}", inline=True)
    embed.add_field(name="前回からの変化", value=change_text, inline=False)
    embed.add_field(name="最近の評価", value=recent_text, inline=False)

    await ctx.send(embed=embed)


@bot.command()
@commands.has_permissions(administrator=True)
async def setorder(ctx, *members: discord.Member):
    if len(members) == 0:
        await ctx.send(
            "❌ 順番に設定するメンバーをメンションしてください。\n\n"
            "使用例：\n"
            "`!setorder @鈴木 @田中 @佐藤`"
        )
        return

    member_ids = [member.id for member in members]

    if len(member_ids) != len(set(member_ids)):
        await ctx.send("❌ 同じメンバーが複数回指定されています。")
        return

    bot_members = [
        member.display_name
        for member in members
        if member.bot
    ]
    if bot_members:
        await ctx.send(
            "❌ Botは担当順に登録できません。\n"
            + "\n".join(f"・{name}" for name in bot_members)
        )
        return

    data = load_data()
    data["member_order"] = member_ids

    # 現在の担当者が未設定の場合だけ初期状態にする
    if data["current_member_id"] is None:
        data["current_index"] = -1

    save_data(data)

    order_text = "\n".join(
        f"{index}. {member.display_name}"
        for index, member in enumerate(members, start=1)
    )
    await ctx.send(
        "✅ 担当順を更新しました！\n\n"
        f"{order_text}"
    )

HB_FILE = "hitblow.json"
hb_games = {}  # user_id -> {"answer": [d1, d2, d3, d4], "tries": int}


def hb_load_scores():
    try:
        with open(HB_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def hb_save_scores(scores):
    with open(HB_FILE, "w", encoding="utf-8") as f:
        json.dump(scores, f, ensure_ascii=False, indent=2)


@bot2.command(name="hitblow")
async def hitblow(ctx):
    uid = ctx.author.id
    digits = _hb_random.sample(range(10), 4)
    hb_games[uid] = {"answer": digits, "tries": 0}
    await ctx.send(
        f"{ctx.author.mention} ヒット＆ブロー開始！\n"
        "0〜9の数字を4つ（重複なし）当ててね。予想は `!guess 1234` の形で送って。\n"
        "やめるときは `!giveup`、ベスト手数ランキングは `!hitblow_ranking`"
    )


@bot2.command(name="guess")
async def guess(ctx, num: str = None):
    uid = ctx.author.id
    game = hb_games.get(uid)
    if game is None:
        await ctx.send("まだ始まってないよ。`!hitblow` で開始してね")
        return
    if num is None or len(num) != 4 or not num.isdigit() or len(set(num)) != 4:
        await ctx.send("4桁の数字（0〜9、重複なし）で予想してね。例：`!guess 1234`")
        return
    guess_digits = [int(c) for c in num]
    answer = game["answer"]
    game["tries"] += 1
    hit = sum(1 for a, g in zip(answer, guess_digits) if a == g)
    blow = sum(1 for g in guess_digits if g in answer) - hit
    if hit == 4:
        tries = game["tries"]
        del hb_games[uid]
        scores = hb_load_scores()
        key = str(uid)
        best = scores.get(key, {}).get("best")
        msg = f"🎉 正解！答えは {''.join(map(str, answer))}。{tries}手で当てたよ！"
        if best is None:
            scores[key] = {"name": ctx.author.display_name, "best": tries}
            hb_save_scores(scores)
            msg += "\n🏆 初記録を保存したよ！"
        elif tries < best:
            scores[key] = {"name": ctx.author.display_name, "best": tries}
            hb_save_scores(scores)
            msg += f"\n🏆 自己ベスト更新！（これまでのベストは {best}手）"
        await ctx.send(msg)
    else:
        await ctx.send(f"{num} → {hit}ヒット {blow}ブロー（{game['tries']}手目）")


@bot2.command(name="giveup")
async def giveup(ctx):
    game = hb_games.pop(ctx.author.id, None)
    if game is None:
        await ctx.send("進行中のゲームはないよ")
    else:
        await ctx.send(f"答えは {''.join(map(str, game['answer']))} でした。また挑戦してね")


@bot2.command(name="hitblow_ranking")
async def hitblow_ranking(ctx):
    scores = hb_load_scores()
    if not scores:
        await ctx.send("まだ記録がないよ")
        return
    ranking = sorted(scores.values(), key=lambda s: s["best"])
    lines = ["🏆 ヒット＆ブロー ベスト手数ランキング"]
    for i, s in enumerate(ranking[:10], 1):
        lines.append(f"{i}位：{s['name']} — {s['best']}手")
    await ctx.send("\n".join(lines))


# ===== bot2 品性値システム追加分 =====
# bot.py の「if not TOKEN:」の直前に貼る。
# hinsei_words.txt（暴言）と praise_words.txt（褒め言葉）を bot.py と同じフォルダに置く。
# 暴言ワードを含む発言で品性値が5下がり、褒め言葉で5上がる（初期値100、最小0、最大100）。
# 既に100の人は褒め言葉でも変化なし、メッセージもなし。
# 品性値は hinsei.json に保存される。
# !hinsei で自分の品性値、!hinsei @相手 で相手の品性値を確認できる。
# 注意: これは「すぎ」反応と統合済みの版。既存の bot2 on_message をこれに置き換えること。

# ===== bot2 on_message 置き換え版（通報・引用除外対応） =====
# 今のコードの on_message だけをこのブロックに置き換える。
# （_load_hinsei_words / _load_praise_words / _hinsei_punish は今のまま使う）
# ・「@相手が「雑魚」って言ってました」と普通に書くだけで通報になる（!report不要）
#   「」の中の言葉で判断し、暴言なら相手-5、褒め言葉なら相手+5
# ・自分の発言の判定では「」の中身を除外する（引用した暴言で自分が下がらない）
# ・通報は1人60秒に1回まで。自分とbotは通報できない

# ===== bot2 品性値システム（全部入り・置き換え用） =====
# 今の品性値まわりのコードを全部消して、これを if not TOKEN: の直前に貼る。
# ・暴言で-5、褒め言葉で+5（初期値100、最小0、最大100、100では褒め言葉でも変化なし）
# ・「@相手が「雑魚」って言ってました」で通報（「」の中身で判断、相手が増減）
# ・自分の判定では「」の中身を除外（引用で自分が下がらない）
# ・0で10秒発言禁止、その後10に回復
# ・!hinsei / !hinsei @相手 で確認、!addinsult 言葉 / !addpraise 言葉 で言葉追加
# ・言葉は hinsei_words.txt / praise_words.txt、値は hinsei.json に保存

import datetime
import re
import time

_HINSEI_DIR = os.path.dirname(os.path.abspath(__file__))
_HINSEI_FILE = os.path.join(_HINSEI_DIR, "hinsei.json")
_HINSEI_WORDS_FILE = os.path.join(_HINSEI_DIR, "hinsei_words.txt")
_PRAISE_WORDS_FILE = os.path.join(_HINSEI_DIR, "praise_words.txt")
_hinsei_report_cooldowns = {}
_REPORT_RE = re.compile(r"「(.+?)」(?:って|と)言って(?:ました|た)", re.DOTALL)


def _load_words(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


def _load_hinsei_words():
    return _load_words(_HINSEI_WORDS_FILE)


def _load_praise_words():
    return _load_words(_PRAISE_WORDS_FILE)


def _load_hinsei():
    try:
        with open(_HINSEI_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_hinsei(data):
    with open(_HINSEI_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _hinsei_key(guild_id, user_id):
    return f"{guild_id or 0}:{user_id}"


def _get_hinsei(data, guild_id, user_id):
    return data.get(_hinsei_key(guild_id, user_id), 100)


def _strip_quotes(text):
    return re.sub(r"「.*?」", "", text, flags=re.DOTALL)


async def _hinsei_punish_member(member, channel, guild_id):
    # 品性値0: 10秒の発言禁止（タイムアウト）にして、その後10に回復する
    try:
        until = discord.utils.utcnow() + datetime.timedelta(seconds=10)
        await member.timeout(until, reason="品性値が0になったため")
        await channel.send(
            f"{member.display_name}は品性値が0になったため、10秒間発言禁止")
    except Exception:
        await channel.send(
            f"{member.display_name}の品性値は0（発言禁止は権限不足で実行できず）")
    await asyncio.sleep(10)
    data = _load_hinsei()
    key = _hinsei_key(guild_id, member.id)
    if data.get(key, 100) == 0:
        data[key] = 10
        _save_hinsei(data)
        await channel.send(f"{member.display_name}の品性値が10に回復")


async def _handle_report(message):
    # 「@相手が「言葉」って言ってました」形式なら処理してTrueを返す
    m = _REPORT_RE.search(message.content)
    if not m or not message.mentions:
        return False
    target = message.mentions[0]
    quoted = m.group(1)
    if target.bot or target.id == message.author.id:
        return True
    insults = [w for w in _load_hinsei_words() if w in quoted]
    praises = [w for w in _load_praise_words() if w in quoted]
    if not insults and not praises:
        await message.channel.send(
            f"「{quoted}」の中に暴言も褒め言葉もないので判定できない")
        return True

    now = time.time()
    last = _hinsei_report_cooldowns.get(message.author.id, 0)
    if now - last < 60:
        await message.channel.send(
            f"通報は60秒に1回まで（あと{int(60 - (now - last))}秒）")
        return True
    _hinsei_report_cooldowns[message.author.id] = now

    data = _load_hinsei()
    guild_id = message.guild.id if message.guild else None
    before = _get_hinsei(data, guild_id, target.id)
    if insults:  # 暴言優先
        after = max(0, before - 5)
        data[_hinsei_key(guild_id, target.id)] = after
        _save_hinsei(data)
        words = "、".join(f"”{w}”" for w in insults)
        await message.channel.send(
            f"{target.display_name}が「{quoted}」って言ってました\n"
            f"暴言を確認しました：{target.display_name}，{words}\n"
            f"品性値が下がります　{before}→{after}")
        if after == 0:
            asyncio.create_task(
                _hinsei_punish_member(target, message.channel, guild_id))
    else:
        if before >= 100:
            await message.channel.send(
                f"{target.display_name}が「{quoted}」って言ってました\n"
                f"褒め言葉を確認しましたが、品性値はすでに最大の100")
            return True
        after = min(100, before + 5)
        data[_hinsei_key(guild_id, target.id)] = after
        _save_hinsei(data)
        words = "、".join(f"”{w}”" for w in praises)
        await message.channel.send(
            f"{target.display_name}が「{quoted}」って言ってました\n"
            f"褒め言葉を確認しました：{target.display_name}，{words}\n"
            f"品性値が上がります　{before}→{after}")
    return True


@bot2.event
async def on_message(message):
    if message.author.bot:
        return

    # コマンドには反応しない
    if message.content.startswith("!"):
        await bot2.process_commands(message)
        return

    # 通報（「@相手が「言葉」って言ってました」）
    if await _handle_report(message):
        return

    # 自分の発言の判定（「」の中身は除外）
    text = _strip_quotes(message.content)
    guild_id = message.guild.id if message.guild else None

    found = [w for w in _load_hinsei_words() if w in text]
    if found:
        data = _load_hinsei()
        before = _get_hinsei(data, guild_id, message.author.id)
        after = max(0, before - 5)
        data[_hinsei_key(guild_id, message.author.id)] = after
        _save_hinsei(data)
        quoted = "，".join(f'"{w}"' for w in found)
        await message.channel.send(
            f"暴言を確認しました：{message.author.display_name}，{quoted}\n"
            f"品性値が下がります　{before}→{after}")
        if after == 0:
            asyncio.create_task(
                _hinsei_punish_member(message.author, message.channel, guild_id))

    praise_found = [w for w in _load_praise_words() if w in text]
    if praise_found:
        data = _load_hinsei()
        before = _get_hinsei(data, guild_id, message.author.id)
        if before < 100:
            after = min(100, before + 5)
            data[_hinsei_key(guild_id, message.author.id)] = after
            _save_hinsei(data)
            quoted = "，".join(f'"{w}"' for w in praise_found)
            await message.channel.send(
                f"褒め言葉を確認しました：{message.author.display_name}，{quoted}\n"
                f"品性値が上がります　{before}→{after}")

    # 「すぎ」反応
    if "すぎ" in message.content:
        before_text = message.content.split("すぎ")[0].strip()
        if before_text:
            await message.channel.send(f"お前{before_text}スギ")
    elif "過ぎ" in message.content:
        before_text = message.content.split("過ぎ")[0].strip()
        if before_text:
            await message.channel.send(f"お前{before_text}スギ")

    await bot2.process_commands(message)


@bot2.command(name="hinsei")
async def hinsei_command(ctx, member=None):
    # !hinsei で自分、!hinsei @相手 で相手の品性値を表示
    target = ctx.author
    if ctx.message.mentions:
        target = ctx.message.mentions[0]
    data = _load_hinsei()
    guild_id = ctx.guild.id if ctx.guild else None
    value = _get_hinsei(data, guild_id, target.id)
    await ctx.send(f"{target.display_name}の品性値：{value}")


@bot2.command(name="addinsult", aliases=["暴言追加"])
async def add_insult_word(ctx, *, word: str = ""):
    word = word.strip()
    if not word:
        await ctx.send("使い方：!addinsult 言葉")
        return
    words = _load_hinsei_words()
    if word in words:
        await ctx.send(f"「{word}」はもう暴言リストに入ってる")
        return
    with open(_HINSEI_WORDS_FILE, "a", encoding="utf-8") as f:
        f.write(word + "\n")
    await ctx.send(f"暴言リストに「{word}」を追加した（現在{len(words) + 1}語）")


@bot2.command(name="addpraise", aliases=["褒め言葉追加"])
async def add_praise_word(ctx, *, word: str = ""):
    word = word.strip()
    if not word:
        await ctx.send("使い方：!addpraise 言葉")
        return
    words = _load_praise_words()
    if word in words:
        await ctx.send(f"「{word}」はもう褒め言葉リストに入ってる")
        return
    with open(_PRAISE_WORDS_FILE, "a", encoding="utf-8") as f:
        f.write(word + "\n")
    await ctx.send(f"褒め言葉リストに「{word}」を追加した（現在{len(words) + 1}語）")

@bot.command(name="order")
async def show_order(ctx):
    data = load_data()
    member_order = data.get("member_order", [])

    if not member_order:
        await ctx.send(
            "📭 担当順はまだ設定されていません。\n"
            "管理者が `!setorder @メンバー1 @メンバー2` "
            "で設定できます。"
        )
        return

    excluded_ids = await get_excluded_users(ctx.guild)
    lines = []

    for index, member_id in enumerate(member_order, start=1):
        try:
            member = ctx.guild.get_member(int(member_id))
        except (TypeError, ValueError):
            member = None

        if member is None:
            lines.append(f"{index}. 不明なメンバー")
            continue

        if member.id in excluded_ids:
            status = "🚫 除外中"
        elif member.id == data.get("current_member_id"):
            status = "📍 現在の担当"
        else:
            status = ""

        lines.append(f"{index}. {member.display_name} {status}".rstrip())

    await ctx.send("📋 担当順\n\n" + "\n".join(lines))


if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN が設定されていません")

if not TOKEN2:
    raise RuntimeError("DISCORD_TOKEN2 が設定されていません")

import random
import os
from collections import defaultdict

ROLES = ["粘着", "救助", "解読", "牽制"]

def load_survivors():
    path = os.path.join(os.path.dirname(__file__), "survivors.txt")
    by_role = defaultdict(list)
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            name, role = line.split(",")
            by_role[role.strip()].append(name.strip())
    return by_role

_MATCH_DIR = os.path.dirname(os.path.abspath(__file__))
_match_sessions = {}  # チャンネルID -> セッション辞書
# 解放通知・クールタイム終了通知・「使った」ボタンが不要な特質
_NO_COOLDOWN_TRAITS = {"リッスン", "監視者", "異常"}


def _load_maps():
    path = os.path.join(_MATCH_DIR, "maps.txt")
    with open(path, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def _load_traits():
    # 戻り値: [(特質名, 解放までの秒数, クールタイム秒数), ...]
    path = os.path.join(_MATCH_DIR, "traits.txt")
    traits = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            name, unlock, cooldown = line.split(",")
            traits.append((name.strip(), int(unlock), int(cooldown)))
    return traits


def _cancel_tasks(session):
    for task in session["tasks"]:
        task.cancel()
    session["tasks"] = []

def _append_word(filename, word):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    with open(path, "a", encoding="utf-8") as f:
        f.write(word + "\n")


@bot2.command(name="addinsult", aliases=["暴言追加"])
async def add_insult_word(ctx, *, word: str = ""):
    global _HINSEI_WORDS
    word = word.strip()
    if not word:
        await ctx.send("使い方：!addinsult 言葉")
        return
    if word in _HINSEI_WORDS:
        await ctx.send(f"「{word}」はもう暴言リストに入ってる")
        return
    _append_word("hinsei_words.txt", word)
    _HINSEI_WORDS = _load_words("hinsei_words.txt", _HINSEI_WORDS)
    await ctx.send(f"暴言リストに「{word}」を追加した")


@bot2.command(name="addpraise", aliases=["褒め言葉追加"])
async def add_praise_word(ctx, *, word: str = ""):
    global _PRAISE_WORDS
    word = word.strip()
    if not word:
        await ctx.send("使い方：!addpraise 言葉")
        return
    if word in _PRAISE_WORDS:
        await ctx.send(f"「{word}」はもう褒め言葉リストに入ってる")
        return
    _append_word("praise_words.txt", word)
    _PRAISE_WORDS = _load_words("praise_words.txt", _PRAISE_WORDS)
    await ctx.send(f"褒め言葉リストに「{word}」を追加した")


async def _cooldown_timer(channel, session):
    # クールタイム終了を伝えて、「ハンターが特質を使った」ボタンを出す
    name, _unlock, cooldown = session["trait"]
    await asyncio.sleep(cooldown)
    if _match_sessions.get(channel.id) is not session:
        return
    view = _TraitUsedView(channel, session)
    await channel.send(f"特質「{name}」のクールタイム終了", view=view)


async def _unlock_notifier(channel, session, traits):
    # 解放時刻ごとにまとめて通知する。最初の通知に特質選択ボタンを付ける
    by_time = {}
    for name, unlock, _cooldown in traits:
        if name in _NO_COOLDOWN_TRAITS:
            continue  # リッスン・監視者・異常は解放通知も出さない
        by_time.setdefault(unlock, []).append(name)
    elapsed = 0
    first = True
    for unlock in sorted(by_time):
        await asyncio.sleep(unlock - elapsed)
        elapsed = unlock
        if _match_sessions.get(channel.id) is not session or session["trait"]:
            return
        names = "、".join(by_time[unlock])
        text = f"{unlock}秒経過：特質「{names}」解放"
        if first:
            first = False
            view = _TraitSelectView(channel, session, traits)
            await channel.send(text + "\nハンターが特質を使ったら選択", view=view)
        else:
            await channel.send(text)


class _TraitUsedView(discord.ui.View):
    def __init__(self, channel, session):
        super().__init__(timeout=None)
        self.channel = channel
        self.session = session

    @discord.ui.button(label="ハンターが特質を使った", style=discord.ButtonStyle.danger)
    async def used_button(self, interaction, button):
        if _match_sessions.get(self.channel.id) is not self.session:
            await interaction.response.send_message("この試合は終了済み", ephemeral=True)
            return
        name, _unlock, cooldown = self.session["trait"]
        await interaction.response.edit_message(
            content=f"ハンターが特質「{name}」を使った。クールタイム終了は{cooldown}秒後",
            view=None)
        task = asyncio.create_task(_cooldown_timer(self.channel, self.session))
        self.session["tasks"].append(task)


class _TraitSelectView(discord.ui.View):
    def __init__(self, channel, session, traits):
        super().__init__(timeout=None)
        self.channel = channel
        self.session = session
        for trait in traits:
            button = discord.ui.Button(label=trait[0], style=discord.ButtonStyle.primary)
            button.callback = self._make_callback(trait)
            self.add_item(button)

    def _make_callback(self, trait):
        async def callback(interaction):
            if _match_sessions.get(self.channel.id) is not self.session:
                await interaction.response.send_message("この試合は終了済み", ephemeral=True)
                return
            if self.session["trait"]:
                await interaction.response.send_message("特質は選択済み", ephemeral=True)
                return
            self.session["trait"] = trait
            name, _unlock, cooldown = trait
            if name in _NO_COOLDOWN_TRAITS:
                await interaction.response.edit_message(
                    content=f"ハンターの特質は「{name}」（クールタイム通知なし）",
                    view=None)
                return
            await interaction.response.edit_message(
                content=f"ハンターの特質は「{name}」。クールタイム終了は{cooldown}秒後",
                view=None)
            task = asyncio.create_task(_cooldown_timer(self.channel, self.session))
            self.session["tasks"].append(task)
        return callback


class _MatchStartView(discord.ui.View):
    def __init__(self, channel, session, traits):
        super().__init__(timeout=None)
        self.channel = channel
        self.session = session
        self.traits = traits

    @discord.ui.button(label="試合開始", style=discord.ButtonStyle.success)
    async def start_button(self, interaction, button):
        if _match_sessions.get(self.channel.id) is not self.session:
            await interaction.response.send_message("この試合は終了済み", ephemeral=True)
            return
        await interaction.response.edit_message(
            content=f"試合開始！ マップ：{self.session['map']}",
            view=None)
        task = asyncio.create_task(
            _unlock_notifier(self.channel, self.session, self.traits))
        self.session["tasks"].append(task)


class _MapSelectView(discord.ui.View):
    def __init__(self, channel, session, maps, traits):
        super().__init__(timeout=None)
        self.channel = channel
        self.session = session
        self.traits = traits
        for map_name in maps[:25]:  # ボタンは最大25個
            button = discord.ui.Button(label=map_name, style=discord.ButtonStyle.secondary)
            button.callback = self._make_callback(map_name)
            self.add_item(button)

    def _make_callback(self, map_name):
        async def callback(interaction):
            if _match_sessions.get(self.channel.id) is not self.session:
                await interaction.response.send_message("この試合は終了済み", ephemeral=True)
                return
            self.session["map"] = map_name
            view = _MatchStartView(self.channel, self.session, self.traits)
            await interaction.response.edit_message(
                content=f"マップ：{map_name}\n試合開始時にボタンを押す",
                view=view)
        return callback


@bot2.command(name="start")
async def match_start_command(ctx):
    if ctx.channel.id in _match_sessions:
        await ctx.send("試合モード中。終了は !finish")
        return
    try:
        maps = _load_maps()
        traits = _load_traits()
    except (OSError, ValueError) as e:
        await ctx.send(f"maps.txt / traits.txt が読み込めなかった: {e}")
        return
    session = {"map": None, "trait": None, "tasks": []}
    _match_sessions[ctx.channel.id] = session
    view = _MapSelectView(ctx.channel, session, maps, traits)
    await ctx.send("マップ選択", view=view)


@bot2.command(name="finish")
async def match_finish_command(ctx):
    session = _match_sessions.pop(ctx.channel.id, None)
    if session is None:
        await ctx.send("試合モード中ではない")
        return
    _cancel_tasks(session)
    await ctx.send("試合モード終了")

@bot2.command()
async def survivor(ctx):
    by_role = load_survivors()
    everyone = [name for names in by_role.values() for name in names]
    picks = random.choices(everyone, k=4)
    await ctx.send("マルチ編成：" + "、".join(picks))

@bot2.command()
async def party(ctx):
    by_role = load_survivors()
    picks = [f"{role}：{random.choice(by_role[role])}" for role in ROLES]
    await ctx.send("ランクマ編成\n" + "\n".join(picks))

async def main():
    async with bot, bot2:
        await asyncio.gather(
            bot.start(TOKEN),
            bot2.start(TOKEN2),
        )


asyncio.run(main())
