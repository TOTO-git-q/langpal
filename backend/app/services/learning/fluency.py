"""Familiar-material fluency practice and its time and rate ledgers."""
import json
import unicodedata
from contextlib import contextmanager
from datetime import timedelta
from statistics import median

from .. import clock
from ..course import lesson


MODES = {'read': 'speed_read', 'listen': 'narrow_listen', 'write': 'freewrite', 'speak': 'speak_432'}
BASE_RATES = {'en': 200, 'ja': 300}
ROUND_LIMITS = (240, 180, 120)
EASY = {'foundation', 'easy', 'beginner'}


def ensure_phases(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS study_phases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        language TEXT NOT NULL,
        strand TEXT NOT NULL CHECK (strand IN ('input','output','form','fluency')),
        activity TEXT NOT NULL,
        active_seconds INTEGER NOT NULL CHECK (active_seconds >= 0),
        ref TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}'
    )""")


def ensure(conn):
    ensure_phases(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS fluency_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        language TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('read','listen','speak','write')),
        genre TEXT NOT NULL DEFAULT 'general',
        units INTEGER NOT NULL DEFAULT 0,
        active_seconds INTEGER NOT NULL DEFAULT 0,
        rate_per_min REAL NOT NULL DEFAULT 0.0,
        comprehension REAL,
        repeated INTEGER NOT NULL DEFAULT 0,
        ref TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}'
    )""")


def record_phase(conn, language, strand, activity, active_seconds, ref, meta, at):
    conn.execute("""INSERT INTO study_phases (at, language, strand, activity, active_seconds, ref, meta_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                 (at, language, strand, activity, active_seconds, ref, json.dumps(meta, ensure_ascii=False)))


def unit_count(language, text):
    if language == 'en':
        return len(text.split())
    return sum(not ch.isspace() and not unicodedata.category(ch).startswith('P') for ch in text)


def _rate(units, seconds):
    return round(60.0 * units / max(5, seconds), 1)


def _question(question, options, answer):
    return {'question': question, 'options': options, 'answer': answer}


# Each passage/clip is paired with two questions about its main point or outcome.
# The answer indices below are zero based.
PASSAGES = {
    'en': [
        ('The Saturday market', 'everyday',
         """Maya goes to the market on Saturday morning. She wants to make lunch with her brother, so she takes a small bag and a list. The first shop has nice apples, but it has no bread. A woman at the next table tells Maya to try the shop by the door. Maya finds bread there, and she buys some cheese as well.

At home, her brother has already put two plates on the table. They had planned to eat in the park, but it has started to rain. They open the window a little and eat at the kitchen table instead. Her brother makes tea while Maya cuts the apples. They can hear the rain, but the room is warm. After lunch, they look at the list again. They have food left for Sunday, so they decide to take a walk the next morning instead of going back to the market.""",
         [_question('Why did Maya go to the market?', ['To buy lunch food', 'To meet a friend', 'To look for work'], 0),
          _question('How did the rain change their plans?', ['They ate later', 'They ate at home', 'They bought more food'], 1)]),
        ('The wrong bus', 'narrative',
         """Leo leaves work a little late. He wants to visit his friend Sam before dinner. Two buses are waiting in front of the station. Leo sees an open door and gets on without looking at the number. After a few minutes he looks out of the window. He cannot see the park or the shops he knows. He asks the driver where they are going.

The driver tells him that this bus goes to the north side of town. Leo needs to go west. At the next stop he gets off. He calls Sam, who tells him to wait by the station and take bus six. This time Leo looks at the number first. When he gets to Sam's house, they have time to cook dinner together. Leo tells Sam about the first bus. The next day Leo puts the bus number in his phone so he can check it before he gets on.""",
         [_question('What caused Leo’s problem?', ['He had no phone', 'He caught the wrong bus', 'The buses stopped running'], 1),
          _question('How did Leo reach Sam’s home?', ['Sam drove him', 'He walked all the way', 'He changed buses'], 2)]),
        ('A quiet library', 'everyday',
         """Nina has a test on Monday. She tries to study at home on Sunday, but her family is in the living room and the television is on. She puts her books in her bag and walks to the library. Near the front door a group of children is listening to a story. Nina likes the sound, but it is hard for her to read there.

A man at the desk tells her about a room upstairs. It has long tables and a sign that asks people to speak quietly. She finds a seat by the window. She reads for an hour, takes a short break, and then writes a few notes. When it is time to go home, she puts a book back on the shelf and thanks the man. She decides to come back on Friday. Next time she will bring a friend so they can study in the same quiet room.""",
         [_question('Why did Nina leave home?', ['To find a book to buy', 'To meet her family', 'To find a quiet place to study'], 2),
          _question('Where did Nina study?', ['In a room upstairs', 'Near the front door', 'In a room at home'], 0)]),
        ('A walk with Dad', 'narrative',
         """On Sunday, Ben and his dad go for a walk before lunch. They usually walk by the river, but today the path is closed. They look at a map near the gate and choose a path through the park. There are small signs along the way, so they stop at each one to see where it goes. Ben asks if they can walk to the top of the hill. His dad says they can if they get home by twelve.

At the top they can see the river and the roofs of their street. They sit for a few minutes, share some water, and take a photo. On the way down they meet their neighbor and say hello. They get back just before lunch. At home Ben shows his mother the photo and tells her about the new path. He wants the whole family to try it next weekend if the weather is clear.""",
         [_question('Why did they change their route?', ['They forgot the map', 'The river path was closed', 'They had to meet a neighbor'], 1),
          _question('What does Ben want to do next weekend?', ['Stay home', 'Go alone', 'Take the family on the new walk'], 2)]),
        ('Dinner with friends', 'everyday',
         """Ella invites two friends to her house for dinner after work. She asks Tom to bring some fruit and asks June to bring something to drink. Ella plans to cook rice and vegetables. Just before six, Tom sends a message. The train is late, and he will need another half hour. June is already at the house, helping Ella get the food ready.

They decide to turn off the heat and wait for Tom. June puts cups on the table while Ella puts the rice in a bowl to keep it warm. They sit in the living room and talk about their week. When Tom finally arrives, he has a bag of fruit and a big smile. They bring the food to the table and start eating together. After dinner they wash the dishes and talk about where to meet next time. They decide to try the small place near the station.""",
         [_question('How did they handle Tom’s delay?', ['They waited for him', 'They went to the station', 'They canceled dinner'], 0),
          _question('What did the friends plan after dinner?', ['To catch the next train', 'To try another place next time', 'To cook at Tom’s that night'], 1)]),
        ('A key at the door', 'narrative',
         """One evening Mia gets home and finds that her front door is locked. She looks in her bag, but the key is not there. She checks her coat and looks in the small bag where she keeps her lunch. Then she remembers putting the key on her desk at work. It is too late to go back because the office is closed.

Mia calls her sister, who has a copy of the key. Her sister is on her way home and can stop by in about twenty minutes. Mia waits on a chair outside the building. The man who lives next door comes home and offers her a glass of water. When her sister arrives, they open the door and go inside. Mia thanks them both. Before bed she puts a small bowl by the door. From now on, she wants to keep her key there when she is at home.""",
         [_question('Why could Mia not get in?', ['The lock broke', 'She was at the wrong door', 'She left her key at work'], 2),
          _question('How did she get inside?', ['Her sister brought a key', 'She found her key in her coat', 'The office opened again'], 0)]),
    ],
    'ja': [
        ('土曜日の買い物', 'everyday',
         """土曜日の朝、まいは弟と昼ごはんを作ることにしました。家には米と卵がありましたが、野菜はありません。まいは小さなかばんを持って、駅の前の店へ行きました。店の人に今日は何が安いか聞くと、トマトが安いと言われました。そこで、トマトと母の好きなりんごを買って帰りました。

家に着くと、弟はもうごはんを炊いていました。まいが野菜を洗い、弟が卵を焼きました。二人は公園で食べるつもりでしたが、雨が降り始めました。それで、台所の窓を少し開けて、家で昼ごはんを食べました。食べ終わるころには雨もやみました。二人は食器を洗ってから、夕方に近くの公園まで散歩に行きました。帰り道で母に会ったので、家で一緒にりんごを食べました。""",
         [_question('まいは何のために店へ行きましたか。', ['昼ごはんの材料を買うため', '弟を迎えるため', '雨を待つため'], 0),
          _question('二人は昼ごはんをどこで食べましたか。', ['公園', '家', '駅の前の店'], 1)]),
        ('駅までの道', 'narrative',
         """夕方、けんは友だちに会うために駅へ向かいました。駅まではいつもバスに乗りますが、この日は道が工事で混んでいました。バスの中から時計を見ると、約束の時間まであと十五分しかありません。けんは次の停留所で降りて、駅まで歩くことにしました。

最初の交差点で右へ曲がると、小さな公園がありました。公園の中を通る道は車が少なく、歩きやすい道でした。駅に着くと、友だちは入り口の近くで待っていました。二人は時間どおりに会うことができ、駅のそばの店で夕食を食べました。帰るとき、けんは友だちに公園の道を教えました。次に駅へ行く日も、荷物が少ないときはあの道を歩こうと思いました。公園の木を見るのも楽しかったからです。""",
         [_question('けんはなぜバスを降りましたか。', ['道が混んでいたから', '夕食を買うため', '公園で友だちに会うため'], 0),
          _question('結局、駅にはいつ着きましたか。', ['約束より一時間後', '夕食の後', '約束に間に合う時間'], 2)]),
        ('図書館の二階', 'everyday',
         """日曜日、あきは月曜日のテストの勉強をしていました。家では家族がテレビを見ていたので、なかなか本に集中できません。あきは教科書とノートをかばんに入れ、歩いて図書館へ行きました。一階では子どもたちが集まって、絵本の話を聞いていました。あきは受付の人に静かな席がないか尋ねました。

受付の人は二階の部屋を教えてくれました。部屋には広い机があり、窓のそばの席が空いていました。あきはそこで本を読み、大事なことをノートに書きました。途中で少し休んで水を飲むと、また最後まで勉強を続けられました。帰るころには外が暗くなっていました。あきは受付の人にお礼を言い、次の週もここで勉強することにしました。今度はクラスの友だちも誘うつもりです。""",
         [_question('あきはどうして図書館に行きましたか。', ['絵本を借りるため', '静かに勉強するため', '水を買うため'], 1),
          _question('図書館のどこで勉強しましたか。', ['受付の前', '一階の入り口', '二階の窓の近く'], 2)]),
        ('新しい散歩道', 'narrative',
         """日曜日の朝、ゆうとお父さんは散歩に出かけました。いつもは川のそばを歩きますが、その日は入り口が閉まっていました。二人は近くにあった地図を見て、公園を通る道を選びました。初めて歩く道なので、分かれ道に来るたびに、小さな案内を見ながら進みました。

道の先には低い山がありました。上まで行くと、川も家の屋根も見えました。二人はそこで座って水を飲み、写真を一枚撮りました。昼ごはんに間に合うように帰り、家でお母さんにも写真を見せました。お母さんはその道を知らなかったので、次はみんなで歩きたいと言いました。ゆうは来週の日曜日も晴れるといいなと思いました。帰りに見つけた広い場所で、お昼を食べるのもいいと思ったからです。""",
         [_question('どうして別の道を歩きましたか。', ['川の道に入れなかったから', '雨が降ったから', '買い物をするため'], 0),
          _question('次は誰とその道を歩きたいですか。', ['近所の人だけ', '家族みんな', '一人で'], 1)]),
        ('友だちとの夕食', 'everyday',
         """金曜日の夜、さきは家で友だちと夕ごはんを食べることにしました。ゆきには飲み物を、たくには果物を持ってきてもらいます。さきは仕事から帰ってすぐ、台所でごはんと野菜を用意しました。ゆきが着いたころ、たくから電車が遅れているという連絡が入りました。

二人は料理の火を止めて、たくを待つことにしました。ゆきはテーブルに皿を並べ、さきは温かいごはんにふたをしました。それから、二人で今週の仕事や休みの予定について話しました。三十分ほどして、たくが果物を持ってやって来ました。三人は一緒に夕ごはんを食べ、食事の後で食器を洗いました。帰る前に次の予定を決めました。今度は家で作る代わりに、駅の近くの小さな店で食べることにしました。""",
         [_question('たくが遅れると聞いて、二人はどうしましたか。', ['駅へ行きました', '先に食べました', '家で待ちました'], 2),
          _question('三人は次にどこで食事しますか。', ['駅の近くの店', 'さきの家', '会社の台所'], 0)]),
        ('玄関のかぎ', 'narrative',
         """夜、みきは仕事を終えて家に帰りました。玄関の前でかばんを開けましたが、かぎが見つかりません。上着の中や昼ごはんの袋も探しました。それから、仕事中にかぎを机の上に置いたことを思い出しました。会社はもう閉まっているので、すぐに取りに戻ることはできません。

みきは、同じかぎを持っている姉に電話をしました。姉はもうすぐ帰るところだったので、二十分くらいで来てくれると言いました。みきは玄関の前で待ちました。となりの人が帰ってきて、水を一杯くれました。姉が着くと、二人はドアを開けて中に入りました。みきは姉ととなりの人にお礼を言いました。寝る前に、玄関に小さな皿を置きました。家に帰ったらいつもその皿の上にかぎを置くつもりです。""",
         [_question('かぎはどこにありましたか。', ['となりの家', '会社の机', '上着の中'], 1),
          _question('みきはどうやって家に入りましたか。', ['姉がかぎを持ってきました', '会社へ取りに帰りました', 'かばんからかぎが出てきました'], 0)]),
    ],
}

LISTENING = {
    'en': [
        ('At the market', ('Can we make lunch at home today?', 'Yes. We have eggs, but we need bread.',
                           'I’ll buy some at the market before it closes.'),
         [_question('What are they planning?', ['A meal at home', 'A day at school', 'Dinner at a restaurant'], 0),
          _question('What will the first speaker do?', ['Cook the eggs', 'Buy bread', 'Close the market'], 1)]),
        ('The bus stop', ('Does this bus go to the library?', 'No. It goes to the park.',
                          'Then I’ll wait here for number six. That’s the library bus.'),
         [_question('Where does the first speaker want to go?', ['The park', 'The library', 'Home'], 1),
          _question('What will the speaker do?', ['Walk to the park', 'Take this bus', 'Wait for another bus'], 2)]),
        ('A quiet room', ('Is there a quiet place to read?', 'Yes, there is a room upstairs. The tables near the door are free.',
                          'Thanks. I’ll take my books up there.'),
         [_question('What does the first speaker need?', ['A place to read', 'A new book', 'A ride home'], 0),
          _question('Where will they go?', ['Outside', 'Upstairs', 'To another building'], 1)]),
        ('The park path', ('Shall we walk by the river?', 'That path is closed today. We can walk through the park.',
                           'Good idea. Let’s go that way.'),
         [_question('Why did their plans change?', ['It is raining', 'One person is tired', 'A path is closed'], 2),
          _question('Where will they walk?', ['Through the park', 'By the river', 'Around the shops'], 0)]),
        ('Dinner plans', ('My train is late. I’ll be home at seven.', 'That’s fine. We’ll keep dinner warm for you.',
                          'Thanks. I’ll bring the fruit when I get there.'),
         [_question('Why is the first speaker calling?', ['To ask for money', 'To report a delay', 'To order dinner'], 1),
          _question('What will happen to dinner?', ['It will be canceled', 'It will be kept warm', 'It will be sent on the train'], 1)]),
        ('A spare key', ('I left my key at work.', 'I have a spare. I can come over in ten minutes.',
                        'Thanks. I’ll wait by the front door.'),
         [_question('What is the problem?', ['The door is broken', 'No one is home', 'A key was left at work'], 2),
          _question('How will they solve it?', ['Someone will bring a spare key', 'They will call the office', 'They will leave'], 0)]),
    ],
    'ja': [
        ('店で買い物', ('今日、家で昼ごはんを作らない？', 'いいよ。卵はあるけど、パンがないね。',
                       'じゃあ、店が閉まる前に買ってくるよ。'),
         [_question('二人は何をする予定ですか。', ['家で昼ごはんを作る', '店で昼ごはんを食べる', '卵を売る'], 0),
          _question('最初の人は何をしますか。', ['店を閉める', 'パンを買う', '卵を焼く'], 1)]),
        ('バス停で', ('このバスは図書館へ行きますか。', 'いいえ、公園までです。',
                      'じゃあ、ここで図書館行きの六番を待ちます。'),
         [_question('最初の人はどこへ行きたいですか。', ['公園', '図書館', '家'], 1),
          _question('その人はこれから何をしますか。', ['公園まで歩く', 'このバスに乗る', '別のバスを待つ'], 2)]),
        ('静かな部屋', ('静かに本を読める所はありますか。', '二階に部屋があります。入り口のそばに空いている席がありますよ。',
                       'ありがとうございます。本を持って行きます。'),
         [_question('最初の人は何を探していますか。', ['読書をする場所', '新しい本', '家に帰るバス'], 0),
          _question('その人はどこへ行きますか。', ['外', '二階', '別の建物'], 1)]),
        ('公園の道', ('川のそばを歩こうか。', '今日は川の道に入れないよ。公園の中なら歩けるよ。',
                      'いいね。公園を通ろう。'),
         [_question('どうして予定を変えましたか。', ['雨が降ったから', '疲れたから', '川の道に入れないから'], 2),
          _question('二人はどこを歩きますか。', ['公園の中', '川のそば', '店の近く'], 0)]),
        ('夕食の前に', ('電車が遅れていて、家には七時に着くよ。', '大丈夫。夕食は温かくしておくね。',
                       'ありがとう。着いたら果物を持っていくよ。'),
         [_question('最初の人は何を知らせていますか。', ['夕食に遅れること', 'お金が必要なこと', '電車に乗れないこと'], 0),
          _question('夕食はどうなりますか。', ['作るのをやめる', '温かくしておく', '駅で食べる'], 1)]),
        ('もう一つのかぎ', ('会社にかぎを忘れたよ。', '同じかぎを持ってるよ。十分でそっちに行ける。',
                           'ありがとう。玄関の前で待ってるね。'),
         [_question('最初の人は何に困っていますか。', ['ドアが壊れた', '家が分からない', 'かぎが会社にある'], 2),
          _question('どうやって解決しますか。', ['もう一つのかぎを持ってきてもらう', '会社に電話する', 'その場を離れる'], 0)]),
    ],
}

SPEAKING = {
    'en': [
        ('A trip to the market', ['You need food for lunch.', 'The first shop has no bread.', 'You buy bread near the door.']),
        ('Going to the station', ['The road is busy.', 'You walk through the park.', 'You meet a friend on time.']),
        ('Studying at the library', ['Home is noisy.', 'You find a quiet seat upstairs.', 'You plan to return with a friend.']),
        ('A walk in the park', ['The river path is closed.', 'You take a photo from the hill.', 'Your family wants to come next time.']),
        ('Dinner with friends', ['One friend’s train is late.', 'You keep the rice warm.', 'Everyone eats together.']),
        ('Getting back into your home', ['Your key is at work.', 'A neighbor gives you water.', 'Your sister brings a spare key.']),
    ],
    'ja': [
        ('市場での買い物', ['昼ごはんの材料が必要です。', '最初の店にはパンがありません。', '入り口の近くの店でパンを買います。']),
        ('駅までの行き方', ['道が混んでいます。', '公園の中を歩きます。', '時間どおりに友だちに会います。']),
        ('図書館で勉強', ['家ではテレビの音がします。', '二階で静かな席を見つけます。', '次は友だちと来るつもりです。']),
        ('公園での散歩', ['川の道には入れません。', '山の上で写真を撮ります。', '次は家族も一緒に行きます。']),
        ('友だちとの夕食', ['友だちの電車が遅れています。', 'ごはんを温かくしておきます。', 'みんなそろって食べます。']),
        ('家に入れないとき', ['会社にかぎを忘れました。', 'となりの人が水をくれます。', '姉がもう一つのかぎを持ってきます。']),
    ],
}

WRITING = {
    'en': [
        'Describe a meal you make often. Start with what you usually buy.',
        'Describe your usual trip to work, school, or the shops.',
        'Write about a quiet place you know and what you do there.',
        'Tell a friend about a short walk you enjoy.',
        'Write about the last time you shared a meal with someone.',
        'Describe what you do when you get home in the evening.',
    ],
    'ja': [
        'よく作る料理について書いてください。いつも何を買うかから始めましょう。',
        '家から学校や会社、または店まで、普段どうやって行くか書いてください。',
        'よく行く静かな場所と、そこで何をするかについて書いてください。',
        '好きな散歩道を友だちに紹介してください。',
        '最近誰かと一緒に食事をしたときのことを書いてください。',
        '夜、家に帰ってからいつも何をするか書いてください。',
    ],
}


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()


def _saved_questions(rows, *, listening=False):
    preferred, other = [], []
    for row in rows:
        options = row.get('choices' if listening else 'options')
        question = row.get('prompt' if listening else 'question')
        answer = row.get('answer')
        if isinstance(question, str) and isinstance(options, list) and type(answer) is int and 0 <= answer < len(options):
            target = preferred if row.get('skill') in {'gist', 'summary', 'function', 'jlpt_gist'} else other
            target.append(_question(question, options, answer))
    return (preferred + other)[:2]


def _read_history(conn, language, ident=None):
    if not (_table_exists(conn, 'reading_exercises') and _table_exists(conn, 'study_events')):
        return
    rows = conn.execute("""SELECT r.id, r.title, r.payload_json, e.data_json FROM reading_exercises r
                           JOIN study_events e ON e.ref = r.id AND e.language = r.language AND e.kind = 'reading'
                           WHERE r.language = ? AND (? IS NULL OR r.id = ?) ORDER BY e.at DESC, r.id""",
                        (language, ident, ident))
    for ref, title, payload, receipt in rows:
        try:
            saved, grade = json.loads(payload), json.loads(receipt)
            items = saved['items']
            easy = saved.get('difficulty') or grade.get('difficulty')
            if easy not in EASY and (easy or grade.get('lookups', 1) > 0
                                     or grade.get('correct', 0) < grade.get('total', 1) * 0.8):
                continue
            text = saved.get('text') or saved.get('passage')
            if not text and items:
                # Legacy sets store a separate evidence paragraph per question.
                text = next((item.get('paragraph') for item in items if item.get('paragraph')
                             and sum(q.get('paragraph') == item['paragraph'] for q in items) >= 2), None)
                items = [item for item in items if item.get('paragraph') == text]
            questions = _saved_questions(items)
            if isinstance(text, str) and unit_count(language, text) and len(questions) == 2:
                yield (f'{language}:read:history:{ref}', title, saved.get('genre') or 'everyday', text, questions)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            continue


def _listen_history(conn, language, ident=None):
    if not _table_exists(conn, 'listening_sessions'):
        return
    rows = conn.execute("""SELECT id, metadata_json, payload_json FROM listening_sessions
                           WHERE language = ? AND graded_at IS NOT NULL AND version = 1
                             AND (? IS NULL OR id = ?) ORDER BY graded_at DESC, id""", (language, ident, ident))
    for ref, metadata, payload in rows:
        try:
            meta = json.loads(metadata)
            if meta.get('difficulty') not in EASY:
                continue
            saved = json.loads(payload)['exercise']
            questions = _saved_questions(saved['questions'], listening=True)
            if len(questions) == 2:
                lines = [{'who': line['speaker'], 'text': line['text']} for line in saved['script']]
                if lines and all(isinstance(line['text'], str) for line in lines):
                    yield (f'{language}:listen:history:{ref}', saved['title'], meta.get('genre') or 'everyday',
                           lines, questions)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            continue


def _builtins(language, mode):
    if language not in BASE_RATES:
        raise ValueError('Fluency practice is available for en and ja')
    if mode == 'read':
        rows = PASSAGES[language]
    elif mode == 'listen':
        rows = [(title, 'everyday', [{'who': who, 'text': line} for who, line in zip('ABA', script)], questions)
                for title, script, questions in LISTENING[language]]
    elif mode == 'write':
        rows = [(prompt, 'everyday') for prompt in WRITING[language]]
    else:
        rows = [(topic, 'everyday', facts) for topic, facts in SPEAKING[language]]
    return [(f'{language}:{mode}:{i + 1}', *row) for i, row in enumerate(rows)]


HISTORY = {'read': _read_history, 'listen': _listen_history}


def _pick(conn, language, mode):
    bank = _builtins(language, mode)
    if mode in HISTORY:
        bank = [*HISTORY[mode](conn, language), *bank]
    last_used = dict(conn.execute("""SELECT ref, MAX(id) FROM fluency_samples
                                    WHERE language = ? AND mode = ? GROUP BY ref""", (language, mode)))
    return min(bank, key=lambda item: last_used.get(item[0], 0))


def _find(conn, mode, ident):
    parts = ident.split(':', 2)
    if len(parts) != 3 or parts[0] not in BASE_RATES or parts[1] != mode:
        raise LookupError('Practice material not found')
    language, _, key = parts
    items = (HISTORY[mode](conn, language, key.removeprefix('history:'))
             if mode in HISTORY and key.startswith('history:') else _builtins(language, mode))
    item = next((item for item in items if item[0] == ident), None)
    if item is None:
        raise LookupError('Practice material not found')
    return language, item


def _target(conn, language, mode, genre):
    rows = conn.execute("""SELECT rate_per_min FROM fluency_samples
                           WHERE language = ? AND mode = ? AND genre = ? AND repeated = 0""",
                        (language, mode, genre)).fetchall()
    minimum = 2 if mode == 'read' else 1
    if len(rows) >= minimum:
        return round(median(row[0] for row in rows), 1)
    return BASE_RATES[language] if mode == 'read' else None


def _public_questions(questions):
    return [{key: question[key] for key in ('question', 'options')} for question in questions]


def _check_seconds(seconds):
    if type(seconds) is not int or seconds < 0:
        raise ValueError('Active seconds must be a non-negative integer')


@contextmanager
def _ledger_write(conn):
    """Roll back a partial sample/phase write while leaving the commit to the caller."""
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    conn.execute('SAVEPOINT fluency_ledger')
    try:
        yield
    except BaseException:
        conn.execute('ROLLBACK TO fluency_ledger')
        raise
    finally:
        conn.execute('RELEASE fluency_ledger')


def _comprehension(questions, answers):
    if len(answers) != len(questions) or any(
            type(a) is not int or not 0 <= a < len(q['options']) for a, q in zip(answers, questions)):
        raise ValueError('Choose one valid answer per question')
    return sum(a == q['answer'] for a, q in zip(answers, questions)) / len(questions)


def _sample(conn, language, mode, genre, ident, at, units, seconds, comprehension=None, repeated=False, meta=None):
    conn.execute("""INSERT INTO fluency_samples (at, language, mode, genre, units, active_seconds,
                         rate_per_min, comprehension, repeated, ref, meta_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                 (at, language, mode, genre, units, seconds, _rate(units, seconds), comprehension, int(repeated),
                  ident, json.dumps(meta or {}, ensure_ascii=False)))


def _record(conn, language, mode, genre, ident, units, seconds, comprehension=None, repeated=False, meta=None):
    at = clock.stamp()
    with _ledger_write(conn):
        _sample(conn, language, mode, genre, ident, at, units, seconds, comprehension, repeated, meta)
        record_phase(conn, language, 'fluency', MODES[mode], seconds, ident, meta or {}, at)


def start_speed_read(conn, language):
    ensure(conn)
    ident, title, genre, text, questions = _pick(conn, language, 'read')
    return {'passage_id': ident, 'title': title, 'text': text, 'genre': genre, 'unit_count': unit_count(language, text),
            'questions': _public_questions(questions), 'target_rate': _target(conn, language, 'read', genre)}


def submit_speed_read(conn, passage_id, active_seconds, answers, repeated=False):
    ensure(conn)
    _check_seconds(active_seconds)
    language, (_, _, genre, text, questions) = _find(conn, 'read', passage_id)
    comprehension = _comprehension(questions, answers)
    units = unit_count(language, text)
    rate, target = _rate(units, active_seconds), _target(conn, language, 'read', genre)
    seen = conn.execute("SELECT 1 FROM fluency_samples WHERE mode = 'read' AND ref = ? LIMIT 1", (passage_id,)).fetchone()
    _record(conn, language, 'read', genre, passage_id, units, active_seconds, comprehension, repeated or bool(seen))
    beat = rate > target and comprehension == 1
    feedback = ('Keep the main ideas in focus as you increase your pace.' if comprehension < 1
                else 'You caught both main ideas. Compare your pace with your target.')
    return {'rate_per_min': rate, 'comprehension': comprehension, 'target_rate': target, 'beat_baseline': beat,
            'units': units, 'active_seconds': active_seconds, 'feedback': feedback}


def start_narrow_listen(conn, language):
    ensure(conn)
    ident, title, genre, _, questions = _pick(conn, language, 'listen')
    return {'clip_id': ident, 'title': title, 'genre': genre, 'questions': _public_questions(questions),
            'audio_url': f'/api/fluency/narrow-listen/{ident}/audio'}


def narrow_listen_audio(conn, clip_id):
    language, (_, _, _, lines, _) = _find(conn, 'listen', clip_id)
    if clip_id.startswith(f'{language}:listen:history:'):
        row = conn.execute('SELECT audio FROM listening_sessions WHERE language = ? AND id = ?',
                           (language, clip_id.split(':', 3)[3])).fetchone()
        if row is None:
            raise LookupError('Practice material not found')
        return row[0]
    return lesson.synthesize(language, lines)


def submit_narrow_listen(conn, clip_id, active_seconds, answers, replays=0, used_captions=False):
    ensure(conn)
    _check_seconds(active_seconds)
    _check_seconds(replays)
    language, (_, _, genre, lines, questions) = _find(conn, 'listen', clip_id)
    comprehension = _comprehension(questions, answers)
    units = unit_count(language, ' '.join(line['text'] for line in lines))
    first_pass = comprehension if replays == 0 and not used_captions else None
    meta = {'replays': replays, 'used_captions': used_captions, 'clean_pass': first_pass == 1,
            'first_pass_comprehension': first_pass}
    _record(conn, language, 'listen', genre, clip_id, units, active_seconds, comprehension, replays > 0, meta)
    return {**meta, 'comprehension': comprehension, 'rate_per_min': _rate(units, active_seconds),
            'units': units, 'active_seconds': active_seconds}


def start_freewrite(conn, language):
    ensure(conn)
    ident, prompt, genre = _pick(conn, language, 'write')
    return {'prompt_id': ident, 'prompt': prompt, 'limit_seconds': 600,
            'target_rate': _target(conn, language, 'write', genre)}


def submit_freewrite(conn, prompt_id, text, active_seconds):
    ensure(conn)
    _check_seconds(active_seconds)
    language, (_, _, genre) = _find(conn, 'write', prompt_id)
    units = unit_count(language, text)
    rate, target = _rate(units, active_seconds), _target(conn, language, 'write', genre)
    _record(conn, language, 'write', genre, prompt_id, units, active_seconds)
    return {'units': units, 'rate_per_min': rate, 'target_rate': target,
            'beat_baseline': target is not None and rate > target,
            'note': 'Keep writing during the timer. Review wording and grammar after you finish.'}


def start_432(conn, language):
    ensure(conn)
    ident, topic, _, facts = _pick(conn, language, 'speak')
    return {'prompt_id': ident, 'topic': topic, 'facts': facts, 'round_limits': list(ROUND_LIMITS)}


def submit_432(conn, prompt_id, rounds):
    ensure(conn)
    language, (_, _, genre, facts) = _find(conn, 'speak', prompt_id)
    if [entry.get('limit_seconds') for entry in rounds] != list(ROUND_LIMITS):
        raise ValueError('Submit the 240, 180, and 120 second rounds in order')
    results = []
    for entry in rounds:
        seconds, limit, covered = entry['active_seconds'], entry['limit_seconds'], entry['facts_covered']
        _check_seconds(seconds)
        if seconds > limit or type(covered) is not int or not 0 <= covered <= len(facts):
            raise ValueError('Round time or fact count exceeds its limit')
        transcript, units = entry.get('transcript'), entry.get('words_or_chars')
        if transcript is not None:
            units = unit_count(language, transcript)
        if type(units) is not int or units < 0:
            raise ValueError('Provide a transcript or a non-negative unit count for every round')
        results.append({'limit_seconds': limit, 'active_seconds': seconds, 'units': units,
                        'facts_covered': covered, 'rate_per_min': _rate(units, seconds)})
    gain = round(results[-1]['rate_per_min'] - results[0]['rate_per_min'], 1)
    seconds = sum(result['active_seconds'] for result in results)
    at = clock.stamp()
    with _ledger_write(conn):
        for index, result in enumerate(results, 1):
            _sample(conn, language, 'speak', genre, prompt_id, at, result['units'], result['active_seconds'],
                    repeated=index > 1, meta={'round': index, 'facts_covered': result['facts_covered'],
                                              'limit_seconds': result['limit_seconds']})
        record_phase(conn, language, 'fluency', 'speak_432', seconds, prompt_id, {'fluency_gain': gain}, at)
    return {'rounds': results, 'fluency_gain': gain, 'active_seconds': seconds}


def overview(conn, language):
    if language not in BASE_RATES:
        raise ValueError('Fluency practice is available for en and ja')
    ensure(conn)
    rates = {mode: [] for mode in MODES}
    latest = dict.fromkeys(MODES)
    for row in conn.execute("""SELECT * FROM fluency_samples WHERE language = ? ORDER BY at DESC, id DESC""",
                            (language,)):
        mode = row['mode']
        metadata = json.loads(row['meta_json'])
        if not row['repeated'] and not (mode == 'listen' and metadata.get('used_captions')):
            rates[mode].append(row['rate_per_min'])
        if latest[mode] is None:
            latest[mode] = {key: row[key] for key in row.keys() if key != 'meta_json'}
            latest[mode]['meta'] = metadata
    since = clock.stamp(clock.now() - timedelta(days=7))
    seconds = dict(conn.execute("""SELECT activity, SUM(active_seconds) FROM study_phases
                                  WHERE language = ? AND strand = 'fluency' AND at >= ? GROUP BY activity""",
                               (language, since)))
    minutes = {mode: round(seconds.get(activity, 0) / 60, 2) for mode, activity in MODES.items()}
    return {'language': language, 'medians': {mode: round(median(values), 1) if values else None
                                              for mode, values in rates.items()},
            'latest_samples': latest, 'minutes_by_mode': minutes,
            'fluency_minutes_7d': round(sum(seconds.get(activity, 0) for activity in MODES.values()) / 60, 2)}
