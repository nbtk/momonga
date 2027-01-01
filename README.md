[![Downloads](https://static.pepy.tech/personalized-badge/momonga?period=total&units=none&left_color=grey&right_color=blue&left_text=Downloads)](https://pepy.tech/project/momonga)

<img src="https://raw.githubusercontent.com/nbtk/momonga/refs/heads/main/logo.png" width="256">

# Momonga
Python Route B Library: A Communicator for Low-voltage Smart Electric Energy Meters

# Description
MomongaはBルートサービスを利用してスマートメーターと通信するPythonライブラリ。ターゲットデバイスはROHM社製Wi-SUNモジュールBP35C2または互換品。

# Tested Devices
- ラトックシステム RS-WSUHA-P
- テセラ・テクノロジー RL7023 Stick-D/DSS
- テセラ・テクノロジー RL7023 Stick-D/IPS
- NTT東日本 UDG-1-WSNE

# Note
- Momongaは`WOPT 01\r`コマンドを実行して、Wi-SUNモジュールがUDPパケットのペイロードをASCIIフォーマットで出力するように設定する。注意: WOPTコマンドは実行回数に制限があるので初回のみ実行し、その設定はWi-SUNモジュールに保存される。
- 一部のWi-SUNモジュールでは`ROPT`コマンドが`FAIL ER04`を返しサポートされない。その場合MomongaはASCII出力で動作していると仮定し、`WOPT`コマンドを実行せずに処理を継続する。
- メソッドは物理量に即して命名しており、ECHONETの英語版ドキュメントの表記とは必ずしも一致しない。対応するEPCを調べる場合はメソッド名ではなくEPCのコード値で検索すること。
- 送信ブロッキングなど諸条件により応答が遅延することがあるため、`get_historical_cumulative_energy_1()`は日を跨ぐタイミングで実行すべきではない。
- Momongaはスマートメーターに問い合わせる側（コントローラ）の通信だけを行う。ECHONET Liteノードとして他の機器からの要求に応える機能（ノードプロファイルやインスタンスリスト通知など）はない。
- プロパティの定義（EDTの長さ、乗率、データなしを表すコードなど）は、ECHONET ConsortiumのMachine Readable Appendix **dataVersion 1.3.2 / release R（2026-06-12、配布物名 MRA_v1.4.0）** の低圧スマート電力量メータクラス（0x0288）および機器オブジェクトスーパークラス（0x0000）に照合している。履歴の収集日時の初期値など、その配布物に含まれない事項はAPPENDIX ECHONET機器オブジェクト詳細規定 **Release R rev.4**、応答待ち時間や再送の手順は低圧スマート電力量メータ・コントローラ間アプリケーション通信インタフェース仕様書 **Version 1.10** による。

# Installation
Python 3.11以降が必要。
```shell
$ pip install momonga
```

# Before You Start
- BルートIDとパスワードは、契約している地域の送配電事業者にBルートサービスを申し込むと発行される。
- デバイスファイルへのパスは、Raspberry Pi OSなどのLinuxでは`/dev/ttyUSB0`など、Windowsでは`COM3`など。Linuxで権限がないというエラーになるときは、実行するユーザーを`dialout`グループに加える。

# Simple Example
下記のコードはPANAセッションを確立し、瞬時電力計測値を取得して表示する。既定値ではPANのスキャンに最大で約2分、PANAセッションの確立に最大で約2分かかる（`scan_retries`、`join_retries`で変わる）。
BルートID、パスワード、デバイスファイルへのパスは適宜変更すること。
```python3
import momonga
import time

rbid = 'SET YOUR ROUTE B ID'
pwd  = 'SET YOUR ROUTE B PASSWORD'
dev  = '/dev/ttyUSB0' # in a case of RaspberryPi OS

with momonga.Momonga(rbid, pwd, dev) as mo:
    while True:
        res = mo.get_instantaneous_power()
        print('no data' if res is None else '%0.1fW' % res)
        time.sleep(60)
```

### Arguments
- rbid: BルートID
- pwd: Bルートパスワード
- dev: Wi-SUNモジュールのデバイスファイルへのパス、または[pyserialのURL](https://pyserial.readthedocs.io/en/latest/url_handlers.html)（`socket://host:port`など）
- baudrate: シリアル通信のボーレート（デフォルト: 115200。`socket://`では無視される）

### Return Value
- mo: Momongaクラスのインスタンス

# Using a Wi-SUN Module over the Network
Wi-SUNモジュールを別の機器に接続し、ネットワーク越しに使うこともできる。その機器で[ser2net](https://github.com/cminyard/ser2net)などのシリアルブリッジを動かし、`dev`に`socket://host:port`を指定する。

`/etc/ser2net.yaml`（環境によっては`/etc/ser2net/ser2net.yaml`）の例:
```yaml
connection: &wisun
  accepter: tcp,127.0.0.1,7000
  connector: serialdev,/dev/ttyUSB0,115200n81,local
  options:
    kickolduser: true
```

- `socket://`を使うときは、`accepter`に`telnet`を付けないこと。telnetでは`0xFF`が制御命令の合図になるため、送信データに含まれる`0xFF`とそれに続くデータが失われ、スマートメーターと通信できない。
- `kickolduser`は、切れた接続がブリッジ側に残っていても再接続できるようにするために必要である。
- `socket://`には暗号化も認証もなく、BルートIDとパスワードが平文で流れる。上の例ではブリッジが外部からの接続を受け付けないので、Momongaを動かす機器からSSHのポート転送を張って使う。

```shell
$ ssh -N -L 7000:127.0.0.1:7000 -o ServerAliveInterval=15 -o ExitOnForwardFailure=yes user@host
```

```python3
dev = 'socket://127.0.0.1:7000'
```

# Logging
Momongaには下記のロガーがある。どれも`momonga`の下にあるので、`logging.getLogger('momonga')`でまとめて設定することもできる。

## momonga.logger
ECHONET Liteスマートメータークラスを抽象化したレイヤのログ

## momonga.session_manager_logger
PANAセッション管理レイヤのログ

## momonga.sk_wrapper_logger
Wi-SUNモジュールとの通信ログ

## momonga.async_logger
`AsyncMomonga`のログ

## Logging Example
```python3
import momonga
import time
import logging

log_fmt = logging.Formatter('%(asctime)s | %(levelname)s | %(name)s - %(message)s')
log_hnd = logging.StreamHandler()
log_hnd.setFormatter(log_fmt)
momonga.logger.addHandler(log_hnd)
momonga.logger.setLevel(logging.DEBUG)
momonga.session_manager_logger.addHandler(log_hnd)
momonga.session_manager_logger.setLevel(logging.DEBUG)
momonga.sk_wrapper_logger.addHandler(log_hnd)
momonga.sk_wrapper_logger.setLevel(logging.DEBUG)

rbid = 'SET YOUR ROUTE B ID'
pwd  = 'SET YOUR ROUTE B PASSWORD'
dev  = '/dev/ttyUSB0' # in a case of RaspberryPi OS

with momonga.Momonga(rbid, pwd, dev) as mo:
    while True:
        res = mo.get_instantaneous_power()
        print('no data' if res is None else '%0.1fW' % res)
        time.sleep(60)
```

BルートIDとパスワードはログに出ないが、DEBUGレベルのログにはスマートメーターのアドレスや製造番号を含む電文がそのまま出る。ログを公開の場に貼るときは確認すること。

# Exception
何を捕捉し、どう対応するかは次のとおり。

| 捕捉する例外 | 意味 | 対応 |
|---|---|---|
| `MomongaConnectionFailure` | 電波、Wi-SUNモジュール、デバイスの問題で接続できない | 待ってから再試行する |
| `MomongaNeedToReopen` | セッションが使えない | セッションを張り直す（`reopen_delays`に任せてもよい） |
| `MomongaResponseNotExpected` | スマートメーターの応答が1回読めなかった | 次のリクエストに進む。`momonga.open()`で起きたときは待ってから再試行する |
| `MomongaResponseNotPossible` | スマートメーターがその要求に応えられない | 要求の内容を見直す |
| `MomongaSkCommandExecutionFailure` | Wi-SUNモジュールが渡された値を受け付けない | 値を見直す |
| `MomongaRuntimeError`、`MomongaValueError` | 呼び出し方か引数の誤り | コードを直す |

主な例外は下記のとおり。`momonga.MomongaError`のような大文字で始まる名前はモジュール`momonga`のもの、`momonga.open()`や`momonga.xmit_timeout`のような小文字の名前は`Momonga`クラスのインスタンスのものを指す（APIの節も同じ）。

## momonga.MomongaError
Momongaが送出する例外すべての基底クラス。原因を問わず「Momonga由来の失敗」をまとめて捕まえたい場合に使う。

## momonga.MomongaRuntimeError
`momonga.open()`を呼ぶ前や`momonga.close()`のあとにリクエストを発行したなど、使い方が誤っているときに送出される。`RuntimeError`のサブクラスでもある。再接続では直らないので、捕捉して再試行するのではなく呼び出し方を直すこと。

## momonga.MomongaValueError
引数の値が受け付けられる範囲を外れているときに送出される。`scan_retries`に0を渡した、`reopen_delays`に負の値が入っていた、`day`に0~99の外を渡した、といった場合。`ValueError`のサブクラスでもある。`MomongaRuntimeError`と同じく呼び出し方の誤りなので、再試行ではなく渡した値を直すこと。

## momonga.MomongaConnectionFailure
セッションが乗っている無線通信やデバイスといったインフラに問題があるときに送出される例外の基底クラス。下記の5つがこれを継承する。原因は違うが、呼び出し側の対応は「待ってから再試行する」で共通なので、個別に列挙せずこれを捕捉すればよい。

- `MomongaSkScanFailure` — PANが見つからない
- `MomongaSkJoinFailure` — PANAセッションを確立できない
- `MomongaTimeoutError` — `momonga.open()`の最初の確認にWi-SUNモジュールが応答しない
- `MomongaIOError` — デバイスファイルやUSBドングルの失敗
- `MomongaSkResponseNotExpected` — Wi-SUNモジュールの応答が読めない

この基底クラス自身が直接送出されることはない。捕捉のためだけに存在する。

対になるのが`MomongaNeedToReopen`で、セッションに異常があるときに送出される。セッションを張り直せば直る可能性が高い。

なお`reopen_delays`が働くのはリクエスト中だけで、`momonga.open()`は対象外。リクエスト中に`MomongaNeedToReopen`が起きると再接続を始める。通知の読み取り（`get_notification()`、`notifications()`）では再接続しない。再接続そのものが上のいずれかで失敗した場合は、次の待機秒数を待ってまた試みる。列を使い切ると`MomongaNeedToReopen`を送出し、そのメッセージに最後の失敗の内容が入る。

## momonga.MomongaSkScanFailure
PANをスキャンしたが見つからなかったときに送出される。スマートメーターと通信できるロケーションか、またBルートIDが正しく設定されているかを確認し、再試行すること。

## momonga.MomongaSkJoinFailure
PANAセッションを確立できなかったときに送出される。BルートIDとパスワードを確認し、再試行すること。

## momonga.MomongaNeedToReopen
スマートメーターに対してコマンドを送信できなかったなどの理由で、スマートメーターに再接続が必要なときに送出される例外の基底クラス。下記の4つがこれを継承する。原因は違うが、呼び出し側の対応は「セッションを張り直す」で共通なので、個別に列挙せずこれを捕捉すればよい。

- `MomongaXmitTimeout` — 制限時間内に送信権を得られない
- `MomongaSkCommandBusy` — 別のSKコマンドが実行中で開始できない
- `MomongaSkCommandCancelled` — `momonga.close()`が実行中のSKコマンドを打ち切った
- `MomongaSkCommandDeadlineExceeded` — SKコマンドに使える時間を使い切った

この基底クラス自身も、応答が得られない、応答を待つあいだにセッションが終わった、再接続に失敗してセッションが失われている、Wi-SUNモジュールがコマンドに応答しない、といった場合に直接送出される。再接続に失敗した場合を除き、`momonga.open()`の途中でも起こる。

対になるのが`MomongaConnectionFailure`で、セッションが乗っているインフラに問題があるときに送出される。

## momonga.MomongaXmitTimeout
`momonga.xmit_timeout`で指定した秒数のあいだにパケットを送信できなかったときに送出される。`MomongaNeedToReopen`のサブクラス。

## momonga.MomongaSkCommandBusy
別のSKコマンドが実行中で、制限時間内にコマンドを開始できなかったときに送出される。`MomongaNeedToReopen`のサブクラス。リクエストの送信中に起きたものは`MomongaXmitTimeout`に変換されて届き、元の例外は`__cause__`に入る。

## momonga.MomongaSkCommandCancelled
`momonga.close()`がセッションを閉じるために、実行中のSKコマンドを打ち切ったときに送出される。`momonga.open()`の途中で他のスレッドが`momonga.close()`を呼んだときも、`momonga.open()`がこれを送出する。`MomongaNeedToReopen`のサブクラス。

## momonga.MomongaSkCommandDeadlineExceeded
SKコマンドを始める前に、そのコマンドに使える時間を使い切っていたときに送出される。Momongaは`momonga.close()`のSKTERM、再JOINのSKJOIN、パケット送信のSKSENDTOに期限を設けており、その期限が過ぎている場合、コマンドを送らずにこの例外を送出する。`MomongaNeedToReopen`のサブクラス。リクエストの送信中に起きたものは、`MomongaSkCommandBusy`と同じく`MomongaXmitTimeout`に変換されて届く。

`MomongaSkCommandBusy`と紛らわしいが別物である。あちらは他のSKコマンドが実行中でロックを取れなかったという意味で、こちらはロックの状態とは無関係に時間が尽きたという意味である。

`TimeoutError`を継承していないので、`asyncio.wait_for()`で自分が指定した待ち時間と取り違えることはない。

## momonga.MomongaTimeoutError
`momonga.open()`の最初にWi-SUNモジュールの出力形式を確認するとき（`ROPT`、`WOPT`コマンド）、応答がなかったときに送出される。応答がないと判断するまでに約5分かかる。それ以外のコマンドに応答がないときは`MomongaNeedToReopen`になる。デバイスファイルのパスと、モジュールが正しく接続されているかを確認すること。

この例外は`TimeoutError`のサブクラスでもある。Python 3.11以降`asyncio.TimeoutError`は`TimeoutError`と同じクラスなので、`await`を`asyncio.wait_for()`で囲んで`asyncio.TimeoutError`を捕捉していると、自分が指定した待ち時間が尽きた場合と区別できない。区別が必要なら`MomongaTimeoutError`を先に捕捉すること。なお`MomongaXmitTimeout`と`MomongaSkCommandBusy`は`TimeoutError`を継承していないので、この問題は起きない。

## momonga.MomongaIOError
シリアルデバイスそのものが失敗したときに送出される。デバイスファイルが存在しない、権限がない、USBドングルが抜けた、URLの書式が誤っている、URLの接続先につながらない、といった場合。pyserialの`SerialException`やOSの`FileNotFoundError`はこの例外に包まれるので、Momongaを使う側がpyserialをimportする必要はない。`__cause__`に元の例外が入っている。

送出されるのは主に`momonga.open()`や`momonga.reopen()`のときで、リクエストの途中でデバイスが失われた場合は`MomongaNeedToReopen`になる。

この例外は`OSError`のサブクラスでもある（`IOError`は`OSError`の別名）。

## momonga.MomongaSkResponseNotExpected
Wi-SUNモジュールの応答が読めなかったときに送出される。項目が欠けている、値が16進数として読めない、といった場合。シリアル回線のノイズや取りこぼしで起こる一過性の失敗なので、`MomongaConnectionFailure`のサブクラスであり、待ってから再試行すればよい。

スマートメーターの応答が読めない場合が`MomongaResponseNotExpected`で、こちらはWi-SUNモジュールの応答が読めない場合にあたる。

なおスキャン中に見つかったPANの記述が読めなかった場合は、Momonga自身がスキャンをやり直すのでこの例外は送出されない。`scan_retries`を使い切ると`MomongaSkScanFailure`になる。

## momonga.MomongaKeyError
Wi-SUNモジュールの応答から必要な項目を取り出せなかったときに送出される。値が読めない場合と区別する必要がなければ、`MomongaSkResponseNotExpected`を捕捉すればよい。`KeyError`のサブクラスでもある。

## momonga.MomongaSkCommandExecutionFailure
Wi-SUNモジュールがコマンドを受け付けなかったとき（`FAIL ERxx`）に送出される例外の基底クラス。エラーコードごとに`MomongaSkCommandUnknownError`、`MomongaSkCommandUnsupported`、`MomongaSkCommandInvalidArgument`、`MomongaSkCommandInvalidSyntax`、`MomongaSkCommandSerialInputError`、`MomongaSkCommandFailedToExecute`のいずれかになる。

パケット送信中に出たものはMomonga自身が再送で吸収し、使い切ると`MomongaNeedToReopen`になる。呼び出し側に届くのは主に`momonga.open()`の途中で、BルートIDやパスワードの書式が誤っている場合などである。

`MomongaConnectionFailure`と`MomongaNeedToReopen`のどちらにも属さない。再接続では直らないので、待って再試行するのではなく渡した値を確認すること。

## momonga.MomongaResponseNotPossible
スマートメーターがリクエストを処理できないと応答したときに送出される。多くの場合、リクエストしたEPC (ECHONET Property Code) をサポートしていないことを意味するが、スマートメーターの一時的な異常、設定しようとした値が範囲外、一度に要求したEPCが多すぎる、といった原因の場合もある。複数のEPCを同時に要求したときは、ひとつでも処理できないEPCがあるとこの例外が送出される。スマートメーターがサポートしているEPCは`momonga.get_properties_to_set_values()`、`momonga.get_properties_to_get_values()`で取得できる。

## momonga.MomongaResponseNotExpected
スマートメーターの応答が読めなかったときに送出される。値の長さが規定と違う、日付や時刻として成り立たない、定義されていない積算電力量の単位が返った、履歴の収集日や収集日時が指定したものと違う、といった場合。フレームとして長さの合わない応答や、要求と対応しない応答は読み捨てて応答を待ち続けるので、この例外にはならない。Wi-SUNモジュールの応答が読めない場合は`MomongaSkResponseNotExpected`で、そちらは待って再試行する対象だが、こちらは違う。セッションが失われたわけではないので、次のリクエストは通ることが多い。ただし`momonga.open()`も積算電力量の単位と係数を読むため、この例外を送出することがある。そのときセッションは開いていないので、待ってから`momonga.open()`をやり直す。通知（`get_notification()`）ではこの例外は送出されず、読めなかったプロパティの値が生のバイト列のまま返り、警告がログに出る。

## Exception Handling Example
```python3
import momonga
import time
import sys

rbid = 'SET YOUR ROUTE B ID'
pwd  = 'SET YOUR ROUTE B PASSWORD'
dev  = '/dev/ttyUSB0' # in a case of RaspberryPi OS

# a connect that failed has just spent minutes scanning or joining,
# so going straight round again spends radio time and changes nothing
CONNECT_RETRY_DELAY = 600.0

while True:
    try:
        with momonga.Momonga(rbid, pwd, dev) as mo:
            while True:
                try:
                    res = mo.get_instantaneous_power()
                except momonga.MomongaResponseNotExpected as e:
                    # one response that could not be read, not a lost session
                    print('%s: %s' % (type(e).__name__, e), file=sys.stderr)
                else:
                    print('no data' if res is None else '%0.1fW' % res)
                time.sleep(60)
    except momonga.MomongaNeedToReopen as e:
        # the session is gone, or came up and never answered - which took
        # minutes to find out. A new one is worth having at once
        print('%s: %s' % (type(e).__name__, e), file=sys.stderr)
    except (momonga.MomongaConnectionFailure, momonga.MomongaResponseNotExpected) as e:
        # the module, the port or the radio is not answering, or what the
        # meter said while connecting could not be read
        print('%s: %s' % (type(e).__name__, e), file=sys.stderr)
        time.sleep(CONNECT_RETRY_DELAY)
```

同じ内容を含む3通りの書き方（自分で張り直す、`reopen_delays`に任せる、何も捕捉しない）を並べた実行可能な例が`tests/error_handling_example.py`にある。

`MomongaResponseNotPossible`、`MomongaRuntimeError`、`MomongaSkCommandExecutionFailure`を捕捉していないのは意図的である。順に、スマートメーターがそのEPCをサポートしていない、使い方が誤っている、モジュールが渡された値を受け付けない、という意味で、どれも再接続では直らない。握りつぶすと原因が見えないまま無限ループになる。

## No Handler At All
`reopen_delays`で無限に再接続を試み、`scan_retries`と`join_retries`を現実的な範囲で大きな値に設定したうえで、稀な例外は捕捉せずギブアップしてプロセスを終了するような選択も取り得る。

```python3
import momonga
import time

from itertools import chain, repeat

rbid = 'SET YOUR ROUTE B ID'
pwd  = 'SET YOUR ROUTE B PASSWORD'
dev  = '/dev/ttyUSB0'

def backoff():
    return chain([60.0, 120.0, 300.0], repeat(600.0))

with momonga.Momonga(rbid, pwd, dev, reopen_delays=backoff,
                     scan_retries=6, join_retries=15) as mo:
    while True:
        res = mo.get_instantaneous_power()
        print('no data' if res is None else '%0.1fW' % res)
        time.sleep(60)
```

# Transmission Restriction
下記のイベントが発生したときMomongaはスマートメーターに対するコマンドの送信をブロッキングする。
1. PANAセッションのライフタイムが尽きたあと、または再認証に失敗したあと、セッションが回復するまでのあいだ
2. 送信データ量が規定値に達しWi-SUNモジュールが送信制限しているとき
3. PANAセッションが終了したとき。回復しなければ`momonga.xmit_timeout`まで待って`MomongaXmitTimeout`になる

したがって開発者はデータ設定または取得関数を呼び出したあと即座に応答が返ってこない可能性を考慮すること。

# No Data

スマートメーターが値を持たないとき、ECHONETは数値のかわりに規定のコードを返す（積算電力量は0xFFFFFFFE、瞬時電力は0x7FFFFFFE、瞬時電流は相ごとに0x7FFE）。瞬時電力と瞬時電流には、値が範囲を超えたことを示すコードもある（瞬時電力は0x7FFFFFFFと0x80000000、瞬時電流は0x7FFFと0x8000）。Momongaはこれらを`None`として返す。

したがって計測値を返す関数は`None`を返しうる。値ごとに`None`を判定してから使うこと。履歴系のように複数の値を含む結果では、値ごとに独立して`None`になる。

# Notification
スマートメーターは定時積算電力量（EPC: 0xEA/0xEB）を毎時0分・30分から5分以内に自動通知する（INF/INFC）。
Momongaはこれらの通知を`get_notification()`で受け取れる。`AsyncMomonga`では`notifications()`も使える。

INFCを受信した場合、Momongaは受信した時点で自動的にINFC_Resを送信する。`get_notification()`を呼んでいるかどうかとは関係しない。この送信はベストエフォートで、送信ブロッキング中などで15秒以内に送出できないときは送信を諦め、警告をログに出す。

読み出していない通知はセッションごとに保持され、セッションを張り直すと破棄される。1000件を超えると古いものから捨てられる（最初に捨てるとき、警告がログに1回出る）。

## Notification Example
```python3
import momonga

rbid = 'SET YOUR ROUTE B ID'
pwd  = 'SET YOUR ROUTE B PASSWORD'
dev  = '/dev/ttyUSB0'

with momonga.Momonga(rbid, pwd, dev) as mo:
    while True:
        notif = mo.get_notification(timeout=2400)
        if notif is None:
            continue  # timed out, or the session ended
        esv = notif['esv']
        for epc, value in notif['properties'].items():
            print(f'ESV: {esv.name}, EPC: {epc:02X}, value: {value}')
```

## Async Notification Example
```python3
import asyncio
import momonga

rbid = 'SET YOUR ROUTE B ID'
pwd  = 'SET YOUR ROUTE B PASSWORD'
dev  = '/dev/ttyUSB0'

async def main():
    async with momonga.AsyncMomonga(rbid, pwd, dev) as mo:
        async for notif in mo.notifications(timeout=2400):
            for epc, value in notif['properties'].items():
                print(f'EPC: {epc:02X}, value: {value}')

asyncio.run(main())
```

# API
メソッドが返す日時は、すべて日本時間で、タイムゾーンの付かない`datetime`である。

## momonga.Momonga(rbid: str, pwd: str, dev: str, baudrate: int = 115200, reset_dev: bool = True, reopen_delays: Iterable[float] | Callable[[], Iterable[float]] | None = None, scan_retries: int = 3, join_retries: int = 3, *, require_encryption: bool = False)
Momongaクラスのインスタンス化。
### Arguments
- rbid: BルートID
- pwd: Bルートパスワード
- dev: Wi-SUNモジュールのデバイスファイルへのパス、または[pyserialのURL](https://pyserial.readthedocs.io/en/latest/url_handlers.html)（`socket://host:port`など）
- baudrate: シリアル通信のボーレート（デフォルト: 115200。`socket://`では無視される）
- reset_dev: `momonga.open()`を実行するときSKRESETコマンドを実行するかどうか
- reopen_delays: `MomongaNeedToReopen` 発生時に再接続を試みるまでの待機秒数の列。`None` の場合は自動再接続しない。再接続が必要になるたびに列の先頭から使われる。再接続に失敗したときは次の待機秒数に進み、使い切ると`MomongaNeedToReopen`を送出する。負の値は、その順番が来たときに`MomongaValueError`になる。働くのはリクエストのあいだだけで、`momonga.open()`と通知の読み取りは対象外。`momonga.open()`の失敗は再接続されずにそのまま送出されるので、無人運転では呼び出し側で再試行すること。`MomongaConnectionFailure`のときは待ってから再試行する。待たずに繰り返しても、電波を使うだけで状況は変わらない。`MomongaNeedToReopen`は、多くの場合、つながったあとスマートメーターが数分間応答しなかったという意味なので、すぐに張り直してもよい。
- scan_retries: PANのスキャンを繰り返す回数。1以上。使い切ると`MomongaSkScanFailure`を送出する
- join_retries: PANAセッションの確立を試みる回数。1以上。1回あたり最大約40秒。使い切ると`MomongaSkJoinFailure`を送出する
- require_encryption: 暗号化できないときに送信しないかどうか（デフォルト: False）。PANAセッションがあるあいだは、どちらでも暗号化して送信する。違いが出るのは、Wi-SUNモジュールがスマートメーターの暗号鍵を持っていないときで、Trueなら送信せず、Falseなら平文で送信する。この説明はBP35A1のコマンドリファレンスによる。他のWi-SUNモジュールでTrueにするときは、手元の機器で通信できることを確かめること

e.g.
```python3
from itertools import chain, repeat

# reconnect up to 3 times, 10 minutes apart
momonga.Momonga(rbid, pwd, dev, reopen_delays=[600.0, 600.0, 600.0])

# reconnect indefinitely, 10 minutes apart
momonga.Momonga(rbid, pwd, dev, reopen_delays=repeat(600.0))

# back off: a minute, then two, then five, then every ten indefinitely
def backoff():
    return chain([60.0, 120.0, 300.0], repeat(600.0))

momonga.Momonga(rbid, pwd, dev, reopen_delays=backoff)

# try harder to join before giving up (scanning is left at its default)
momonga.Momonga(rbid, pwd, dev, join_retries=15)
```

`reopen_delays`は再接続のたびに列の先頭から使われる。リストでも、一度しか回せないイテレータでも同じで、後者は内部で再生される。ただしその再生はひとつのインスタンスの中だけで成り立つ。**同じイテレータを別のインスタンスに渡すと前回の続きから始まる**ので、上のバックオフを`chain(...)`のまま渡すと最初のセッションだけバックオフが機能し、以降は10分固定になる。コーラブルを渡せば毎回新しい列が作られ、インスタンスをまたいでもバックオフが機能する。

## momonga.xmit_retries
ひとつのリクエストを送信する回数の上限。最初の1回を含み、Wi-SUNモジュールが送信に失敗した回も数える。1以上。使い切ると`MomongaNeedToReopen`を送出する。既定値は12。

Wi-SUNモジュールが送信コマンドそのものを`FAIL`で拒否した場合はこの回数とは別で、3秒おきに3回まで試み、それでも受け付けられなければ`MomongaNeedToReopen`を送出する。

## momonga.recv_timeout
1回の送信に対して応答を待つ秒数。超えると、新しいトランザクションIDを付けて送り直す。0より大きい数値を指定する。既定値は12。

送り直したあとに、それより前の送信に対する応答が届いた場合も、そのリクエストの応答として受け取る。

アプリケーション通信インタフェース仕様書は、プロパティ1つの要求で20秒、複数のプロパティや積算電力量計測値履歴の要求で60秒を、応答を待つ最短の時間としている。既定値はこれより短い。応答は通常数秒で届き、届かないときは電波で失われていることが多いので、早く送り直すためである。仕様の時間に合わせる場合や、応答の遅いスマートメーターで使う場合は、大きな値を指定する。

スマートメーターが応答しないとき、ひとつのリクエストを諦めるまでにかかる時間はおおむね`momonga.xmit_retries`と`momonga.recv_timeout`の積になる。既定値では約2分半。ただしこれは応答を待つ時間だけで、送信ブロッキング中の待ち時間は含まない。そちらは`momonga.xmit_timeout`が上限になる。

## momonga.xmit_timeout
ひとつのリクエストが送信権を得るまでに待つ秒数の上限。送信ブロッキングが続いてこの秒数を超えると`MomongaXmitTimeout`を送出する。`MomongaNeedToReopen`のサブクラスなので、`reopen_delays`を指定していれば自動再接続の対象になる。既定値は300。

この上限はリクエスト全体に対して1回分で、`momonga.xmit_retries`の回数だけ繰り返されることはない。0以上の数値を指定すること。Wi-SUNモジュールがパケットを受け付けるまでの時間も含むので、`0`を指定すると何も送信できず、すべてのリクエストが失敗する。`None`は指定できない。できるだけ長く待つ場合は`3600`を指定すること。送信ブロッキングの解除を待つ時間は、これより大きな値を指定しても1時間が上限で、そのときは`MomongaNeedToReopen`になる。

`momonga.open()`が内部で発行するリクエスト（積算電力量の単位と係数の取得）にも同じ上限が適用される。PANのスキャンとPANAセッションの確立は対象外なので、影響を受けるのはこれらのリクエストだけである。スマートメーターが係数を返さないときは、Getプロパティマップの取得も加わる。

## momonga.internal_xmit_interval
Momongaが続けて送信するときに空ける秒数。0以上。既定値は5。

使われるのは次の2箇所。

- `momonga.open()`のなか。PANAセッション確立の直後と、積算電力量の単位・係数を取得したそれぞれの後（既定値では合計15秒。スマートメーターが係数を返さないときは、Getプロパティマップを取得するので20秒）
- Wi-SUNモジュールがパケットを送信できなかったと通知したときの、送り直しの前（送信完了通知`EVENT 21`の結果が失敗だった場合）

スマートメーターから応答が返らず`momonga.recv_timeout`で打ち切ったときの送り直しには使われない。この場合は待たずに送り直す。

これらのパラメータはインスタンス化したあとに変更できる。

e.g.
```python3
mo = momonga.Momonga(rbid, pwd, dev)
mo.recv_timeout = 30  # longer, for a meter that answers slowly
mo.xmit_retries = 3   # give up sooner and let reopen_delays rebuild the session
mo.xmit_timeout = 300 # give up after five minutes of blocked transmission
```

## momonga.open()
PANをスキャンし、PANAセッションの確立を行う。自身を返すので`with`のほか`mo = Momonga(...).open()`とも書ける。すでに開いている場合や、再接続に失敗してセッションが失われている場合は、`momonga.reopen()`と同じ動作になり、他のスレッドからの見え方も同じである。他のスレッドが接続している最中に呼んだ場合は、その完了を待ち、接続できていればそのセッションを使う。

所要時間はPANのスキャンとPANAセッションの確立が支配的で、電波状況によって数十秒から数分かかる。確立できなかった場合も、`MomongaSkScanFailure`または`MomongaSkJoinFailure`を送出するまでに同程度の時間がかかる。既定値での上限はスキャンが約2分（17秒＋35秒＋69秒）、確立が約2分（40秒×3回）で、`scan_retries`と`join_retries`を増やせばそのぶん延びる。PANAセッションを確立できても、そのあとスマートメーターが応答しなければ、さらに約2分半待って`MomongaNeedToReopen`を送出する。`reopen_delays`で再接続の間隔を決めるときは、1回の再接続にこの時間が加わることを見込むこと。
### Arguments
- Void
### Return Value
- Momonga: 自身

## momonga.close()
PANAセッションを終了し、デバイスを解放する。すでに閉じている場合に呼んでもよい。

他のスレッドのリクエストが応答や再接続を待っている場合、そのリクエストは`MomongaNeedToReopen`で終わり、閉じたセッションが自動で開き直されることはない。`close()`のあとに発行したリクエストは`MomongaRuntimeError`になる。再び使うには`momonga.open()`か`momonga.reopen()`を呼ぶ。
### Arguments
- Void
### Return Value
- None

## momonga.reopen()
PANAセッションを一度終了し、張り直す。`MomongaNeedToReopen`を受け取ったあとに手動で再接続するときに使う。`reopen_delays`を指定している場合は自動で呼ばれるので、通常は直接呼ぶ必要はない。

再接続のあいだ`momonga.is_open`はFalseになる。この間に他のスレッドから発行されたリクエストは`MomongaNeedToReopen`となり、`reopen_delays`を指定していれば、そのリクエスト自身の待機列に従って再試行される。その時点で再接続が済んでいれば、新しいセッションをそのまま使う。`momonga.get_notification()`は`timeout`の範囲で再接続の完了を待ってから、新しいセッションの通知を返す。複数のスレッドが同時に呼んだ場合、あとの呼び出しは先の再接続を待ち、それが成功していれば何もせずに戻る。再接続が始まる前から通知を待っていた`momonga.get_notification()`は、すぐに`None`を返す。

`reopen_delays`による再接続が失敗して次の試行を待っているあいだも、他のスレッドからの見え方は同じである。最初の試行を待つあいだは元のセッションがまだ開いているので、他のスレッドのリクエストはそのセッションで送信される。
### Arguments
- Void
### Return Value
- None

## momonga.is_open / momonga.energy_unit / momonga.energy_coefficient
読み出し用の属性。

- `momonga.is_open`: セッションが開いているか（`bool`）。`momonga.open()`が積算電力量の単位と係数を取得し終えたときに`True`になる。電波の途絶などでセッションが失われても、`close()`か再接続が行われるまでは`True`のままになる。リクエストが`MomongaNeedToReopen`で失敗しても`False`にはならないので、通信できるかどうかの判定には使えない
- `momonga.energy_unit`: 積算電力量の単位（1 kWhに対する乗率、`int | float`）。`momonga.open()`が取得する
- `momonga.energy_coefficient`: 積算電力量の係数（`int`）。`momonga.open()`が取得する。スマートメーターが係数（EPC: 0xD3）をサポートしていないときは1。サポートしているのに取得できなかったときは、`momonga.open()`が`MomongaNeedToReopen`を送出する。サポートしているかどうかを読み取れなかったときは、警告をログに出して1とする

## momonga.lqi / momonga.rssi
最後にスマートメーターから届いたパケットの受信品質。通知や、読み捨てた応答も含む。読み取り専用。

- `momonga.lqi`: 受信品質を表す0-255の値（`int`）
- `momonga.rssi`: 受信電力（`float`、dBm）。`0.275 × lqi - 104.27`で算出。この式はROHM社の資料によるもので、他社製のWi-SUNモジュールでは未検証

`momonga.open()`を呼ぶ前は両方とも`None`。`momonga.open()`が積算電力量の単位と係数を取得するので、戻ったときにはその応答の値が入っている。BP35A1系のWi-SUNモジュールやUDG-1-WSNEはERXUDPに受信品質を含めないため、その場合は`None`のままになる。

セッションを張り直すときにいったん`None`に戻り、新しいセッションで届いたパケットの値になる。

e.g.
```python3
with momonga.Momonga(rbid, pwd, dev) as mo:
    while True:
        res = mo.get_instantaneous_power()
        reading = 'no data' if res is None else '%0.1fW' % res
        print('%s (rssi: %s dBm)' % (reading, mo.rssi))
        time.sleep(60)
```

## momonga.get_operation_status()
スマートメーターの状態を取得する。
### Arguments
- Void
### Return Value
- bool | None: スマートメーターの状態 (True: オン, False: オフ, None: 不明)

## momonga.get_installation_location()
### Arguments
- Void
### Return Value
- str: スマートメーターの設置場所。次のいずれか
  - 場所の名前と場所番号。番号の0は、番号が未設定であることを表す。名前は`living room`、`dining room`、`kitchen`、`bathroom`、`toilet`、`washroom`、`hallway`、`room`、`stairs`、`entrance`、`storage room`、`garden/perimeter`、`garage`、`veranda`、`other`
  - `'location not set'`: 未設定
  - `'location not fixed'`: 場所が定まっていない
  - `'location information: '`に続けて、位置情報の16バイトを表す16進数
  - `'user defined: 80'`など: 設置者が独自に定義した値（0x80~0xFE）。末尾は16進数のコード
  - `'not implemented'`: 将来のために予約された値。仕様で意味が定められたときは、その名前に変わる

e.g.
```python3
'garden/perimeter 1'
```

## momonga.get_standard_version()
### Arguments
- Void
### Return Value
- str: 規格バージョン

e.g.
```python3
'F.0'
```

## momonga.get_fault_status()
### Arguments
- Void
### Return Value
- bool | None: スマートメーターの異常発生状態 (True: 異常有, False: 異常無, None: 不明)

## momonga.get_manufacturer_code()
### Arguments
- Void
### Return Value
- bytes: 3バイトのメーカーコード

## momonga.get_serial_number()
### Arguments
- Void
### Return Value
- str: 製造番号。12文字。短い番号では、スマートメーターが余りを埋めた空白またはNUL文字が末尾に残る

## momonga.get_current_time_setting()
### Arguments
- Void
### Return Value
- datetime.time: 現在時刻設定

## momonga.get_current_date_setting()
### Arguments
- Void
### Return Value
- datetime.date: 現在年月日設定

## momonga.get_properties_for_status_notification()
### Arguments
- Void
### Return Value
- set: 状変アナウンスプロパティマップ。`EchonetPropertyCode`にないコードは`int`のまま入る（Set、Getプロパティマップも同じ）。このセットに含まれるEPCの値変化をスマートメーターが自動通知する。通知の受け取りには`get_notification()`（`AsyncMomonga`では`notifications()`も）を使用する
```python3
{<EchonetPropertyCode.operation_status: 128>,
 <EchonetPropertyCode.installation_location: 129>,
 <EchonetPropertyCode.fault_status: 136>}
```

## momonga.get_properties_to_set_values()
### Arguments
- Void
### Return Value
- set: Setプロパティマップ
```python3
{<EchonetPropertyCode.installation_location: 129>,
 <EchonetPropertyCode.day_for_historical_data_1: 229>,
 <EchonetPropertyCode.time_for_historical_data_2: 237>}
```

## momonga.get_properties_to_get_values()
### Arguments
- Void
### Return Value
- set: Getプロパティマップ
```python3
{<EchonetPropertyCode.operation_status: 128>, <EchonetPropertyCode.installation_location: 129>,
 <EchonetPropertyCode.standard_version_information: 130>, <EchonetPropertyCode.fault_status: 136>,
 <EchonetPropertyCode.manufacturer_code: 138>, <EchonetPropertyCode.serial_number: 141>,
 <EchonetPropertyCode.current_time_setting: 151>, <EchonetPropertyCode.current_date_setting: 152>,
 <EchonetPropertyCode.properties_for_status_notification: 157>, <EchonetPropertyCode.properties_to_set_values: 158>,
 <EchonetPropertyCode.properties_to_get_values: 159>, <EchonetPropertyCode.coefficient_for_cumulative_energy: 211>,
 <EchonetPropertyCode.number_of_effective_digits_for_cumulative_energy: 215>,
 <EchonetPropertyCode.measured_cumulative_energy: 224>, <EchonetPropertyCode.unit_for_cumulative_energy: 225>,
 <EchonetPropertyCode.historical_cumulative_energy_1: 226>, <EchonetPropertyCode.measured_cumulative_energy_reversed: 227>,
 <EchonetPropertyCode.historical_cumulative_energy_1_reversed: 228>, <EchonetPropertyCode.day_for_historical_data_1: 229>,
 <EchonetPropertyCode.instantaneous_power: 231>, <EchonetPropertyCode.instantaneous_current: 232>,
 <EchonetPropertyCode.cumulative_energy_measured_at_fixed_time: 234>,
 <EchonetPropertyCode.cumulative_energy_measured_at_fixed_time_reversed: 235>,
 <EchonetPropertyCode.historical_cumulative_energy_2: 236>, <EchonetPropertyCode.time_for_historical_data_2: 237>}
```

## momonga.get_route_b_id()
Bルート識別番号を取得する。
### Arguments
- Void
### Return Value
- dict: `{'manufacturer code': bytes, 'authentication id': bytes}`

## momonga.get_one_minute_measured_cumulative_energy()
1分毎の積算電力量計測値を取得する。
### Arguments
- Void
### Return Value
- dict: 収集日時と正方向および逆方向の積算電力量(kWh)

e.g.
```python3
{'timestamp': datetime.datetime,
 'cumulative energy': {'normal direction': int | float | None,
                       'reverse direction': int | float | None}}
```

## momonga.get_coefficient_for_cumulative_energy()
積算電力量計測値、履歴を実使用量に換算する係数を取得する。Momongaが出力する結果には適宜この値が乗じられている。
### Arguments
- Void
### Return Value
- int: 係数

## momonga.get_number_of_effective_digits_for_cumulative_energy()
積算電力量計測値の有効桁数を取得する。
### Arguments
- Void
### Return Value
- int: 有効桁数

## momonga.get_measured_cumulative_energy(reverse: bool = False)
積算電力量計測値を取得する。
### Arguments
- reverse: Trueのとき逆方向の積算電力量を取得する
### Return Value
- int | float | None: 積算電力量(kWh)。スマートメーターが値を持たないときはNone

## momonga.get_unit_for_cumulative_energy()
積算電力量計測値、履歴の単位（1 kWhに対する乗率）を取得する。Momongaが出力する結果には適宜この値が乗じられている。
### Arguments
- Void
### Return Value
- int | float: 積算電力量の単位（1 kWhに対する乗率）

## momonga.get_historical_cumulative_energy_1(day: int = 0, reverse: bool = False)
積算電力量計測値履歴1を取得する。収集日の設定と履歴の取得を続けて行い、返ってきた履歴の収集日が`day`と違う場合は`MomongaResponseNotExpected`を送出する。同じインスタンスを使う他のスレッドの設定が、そのあいだに割り込むことはない。履歴2、履歴3も同様に収集日時を確かめる。
### Arguments
- day: 積算履歴収集日 0~99 (0: 当日、1~99: 何日前か)
- reverse: Trueのとき逆方向の積算電力量を取得する
### Return Value
- list: 収集日時と積算電力量(kWh)。0時00分から30分ごとに48コマ

e.g.
```python3
[{'timestamp': datetime.datetime,
  'cumulative energy': int | float | None}]
```
`request_to_get()`で履歴1を取得したときは、収集日が未設定（スマートメーターの初期値）なら収集日時がNoneになる。

注意: スマートメーターが返すのは「何日前か」だけなので、各コマの日時はMomongaが、動かしている機器の時計から日本時間の今日を求めて計算している。機器の時計を合わせておくこと（タイムゾーンの設定は問わない）。取得中に日を跨ぐと1日ずれることがある。

## momonga.set_day_for_historical_data_1(day: int = 0)
積算履歴収集日1を設定する。`request_to_get()`で履歴1を取得するときに使う。`get_historical_cumulative_energy_1()`は引数の`day`で設定し直すので、この設定は上書きされる。
### Arguments
- day: 積算履歴収集日 0~99 (0: 当日、1~99: 何日前か)
### Return Value
- None

## momonga.get_day_for_historical_data_1()
積算履歴収集日1を取得する。
### Arguments
- Void
### Return Value
- int | None: 積算履歴収集日1。未設定（スマートメーターの初期値）のときはNone

## momonga.get_instantaneous_power()
瞬時電力計測値を取得する。
### Arguments
- Void
### Return Value
- int | None: 瞬時電力測定値(W)。スマートメーターが値を持たないとき、または値が範囲を超えたときはNone

## momonga.get_instantaneous_current()
瞬時電流計測値を取得する。
### Arguments
- Void
### Return Value
- dict: R相瞬時電流(A)とT相瞬時電流(A)。相ごとに、値を持たないとき、または値が範囲を超えたときはNone

e.g.
```python3
{'r phase current': float | None,
 't phase current': float | None}
```

## momonga.get_cumulative_energy_measured_at_fixed_time(reverse: bool = False)
定時積算電力量計測値を取得する。
### Arguments
- reverse: Trueのとき逆方向の積算電力量を取得する
### Return Value
- dict: 収集日時と積算電力量(kWh)。積算電力量は、値を持たないときはNone

e.g.
```python3
{'timestamp': datetime.datetime,
 'cumulative energy': int | float | None}
```

## momonga.get_historical_cumulative_energy_2(timestamp: datetime.datetime | None = None, num_of_data_points: int = 12)
積算履歴収集日時、収集コマ数ならびに積算電力量の計測結果履歴を、正・逆 30 分毎のデータで過去最大6時間分取得する。
### Arguments
- timestamp: 収集日時 (Noneのときは現時刻)。日本時間で指定する。タイムゾーン付きの`datetime`は日本時間に直して使う。分は0分または30分に切り捨てられる
- num_of_data_points: 収集コマ数 1~12
### Return Value
- list: 収集日時と正方向および逆方向の積算電力量(kWh)。新しい順に並ぶ

e.g.
```python3
[{'timestamp': datetime.datetime,
  'cumulative energy': {'normal direction': int | float | None,
                        'reverse direction': int | float | None}}]
```

## momonga.set_time_for_historical_data_2(timestamp: datetime.datetime, num_of_data_points: int = 12)
積算履歴収集日時ならびに収集コマ数を設定する。`request_to_get()`で履歴2を取得するときに使う。`get_historical_cumulative_energy_2()`は引数の値で設定し直すので、この設定は上書きされる。
### Arguments
- timestamp: 収集日時。日本時間で指定する。タイムゾーン付きの`datetime`は日本時間に直して使う
- num_of_data_points: 収集コマ数 1~12
### Return Value
- None

## momonga.get_time_for_historical_data_2()
積算履歴収集日時ならびに収集コマ数を取得する。
### Arguments
- Void
### Return Value
- dict: 収集日時と収集コマ数。未設定（スマートメーターの初期値）のとき、収集日時はNone

e.g.
```python3
{'timestamp': datetime.datetime | None,
 'number of data points': int}
```

## momonga.get_historical_cumulative_energy_3(timestamp: datetime.datetime | None = None, num_of_data_points: int = 10)
積算履歴収集日時、収集コマ数ならびに積算電力量の計測結果履歴を、正・逆 1 分毎のデータで過去最大10分間分取得する。
### Arguments
- timestamp: 収集日時 (Noneのときは現時刻)。日本時間で指定する。タイムゾーン付きの`datetime`は日本時間に直して使う
- num_of_data_points: 収集コマ数 1~10
### Return Value
- list: 収集日時と正方向および逆方向の積算電力量(kWh)。新しい順に並ぶ

e.g.
```python3
[{'timestamp': datetime.datetime,
  'cumulative energy': {'normal direction': int | float | None,
                        'reverse direction': int | float | None}}]
```

## momonga.set_time_for_historical_data_3(timestamp: datetime.datetime, num_of_data_points: int = 10)
積算履歴収集日時ならびに収集コマ数を設定する。`request_to_get()`で履歴3を取得するときに使う。`get_historical_cumulative_energy_3()`は引数の値で設定し直すので、この設定は上書きされる。
### Arguments
- timestamp: 収集日時。日本時間で指定する。タイムゾーン付きの`datetime`は日本時間に直して使う
- num_of_data_points: 収集コマ数 1~10
### Return Value
- None

## momonga.get_time_for_historical_data_3()
積算履歴収集日時ならびに収集コマ数を取得する。
### Arguments
- Void
### Return Value
- dict: 収集日時と収集コマ数。未設定（スマートメーターの初期値）のとき、収集日時はNone

e.g.
```python3
{'timestamp': datetime.datetime | None,
 'number of data points': int}
```

## momonga.request_to_set(day_for_historical_data_1: dict | None = None, time_for_historical_data_2: dict | None = None, time_for_historical_data_3: dict | None = None)
複数のECHONETプロパティを一括設定するためのインタフェース。指定した引数だけが1回のリクエストにまとめられる。すべてNoneのときは何も送信しない。
### Arguments
- day_for_historical_data_1: `momonga.set_day_for_historical_data_1()`に渡す引数
- time_for_historical_data_2: `momonga.set_time_for_historical_data_2()`に渡す引数
- time_for_historical_data_3: `momonga.set_time_for_historical_data_3()`に渡す引数
### Return Value
- None

e.g.
```python3
import datetime

with momonga.Momonga(rbid, pwd, dev) as mo:
    mo.request_to_set(
        day_for_historical_data_1={'day': 1},
        time_for_historical_data_2={'timestamp': datetime.datetime.now(datetime.timezone.utc),
                                    'num_of_data_points': 12},
    )
```

## momonga.request_to_get(properties: set[EchonetPropertyCode])
複数のECHONETプロパティを一括取得するためのインタフェース。1回のリクエストにまとめて送信する。空の集合を渡すと何も送信せず、空の辞書を返す。

- スマートメーターが一度に受け付けるプロパティの数には上限がある。仕様がスマートメーターに求めるのは、APPENDIXのRelease R以降に対応する機種で7つまでの対応である。それより前の機種では、もっと少ないことがある。超えると`MomongaResponseNotPossible`になる
- 積算電力量計測値履歴（EPC: 0xE2/0xE4/0xEC/0xEE）は、他のプロパティとまとめて取得できないスマートメーターがある。履歴は、そのときスマートメーターに設定されている収集日または収集日時のものが返る。未設定のときは各コマの収集日時がNoneになる
- `EchonetPropertyCode`にないコードを渡すと、何も送信せずに`MomongaRuntimeError`を送出する
### Arguments
- properties: EchonetPropertyCodeの集合
### Return Value
- dict: EchonetPropertyCodeと結果。結果の形は、対応する`get_`で始まるメソッドの戻り値と同じ

e.g.
```python3
import time

from momonga import EchonetPropertyCode as EPC

with momonga.Momonga(rbid, pwd, dev) as mo:
    while True:
        res = mo.request_to_get({
            EPC.instantaneous_power,
            EPC.instantaneous_current,
            EPC.measured_cumulative_energy,
        })

        for epc, r in res.items():
            print(f'epc: {epc.name}, result: {r}')

        time.sleep(60)
```

## momonga.get_notification(timeout: int | float | None = None)
スマートメーターからの通知（INF/INFC）を受け取る。INFCに対するINFC_Resは、この関数とは別に受信した時点で自動送信される。
### Arguments
- timeout: 待機秒数。Noneのとき通知が届くまでブロッキングする
### Return Value
- Notification | None: 通知データ。タイムアウト時はNone。待っているあいだにセッションが終わったときや、受信した通知が壊れていたときも、`timeout`を待たずにNoneを返す

失われたセッションに対して呼ぶと`MomongaNeedToReopen`を送出する。`reopen_delays`が働くのはリクエストだけで、通知を読むだけでは再接続しない。`momonga.reopen()`を呼ぶか、何かリクエストを発行すること。

`Notification`（`momonga.Momonga.Notification`）は`TypedDict`で、キーは`'esv'`（`EchonetServiceCode`）と`'properties'`（EPCと値の辞書）の2つ。実体は`dict`なので、そのまま添字で読める。値の形は`request_to_get()`と同じで、値のない通知では`None`になる。`EchonetPropertyCode`にないEPCは、キーが`int`、値が`bytes`になる。読めなかった値も`bytes`のまま入る。

```python3
{'esv': momonga.EchonetServiceCode.inf,
 'properties': {momonga.EchonetPropertyCode.cumulative_energy_measured_at_fixed_time: ...}}
```

### Note: timeout=None is not recommended
PANAセッションが切断された場合でも、スマートメーターやWi-SUNモジュールが状態変化の通知（`EVENT`）を送出せずに沈黙する状態（電波途絶、スマートメーター電源断など）では、MomongaはPANAセッションの切断を検知できない。その場合`get_notification(timeout=None)`は無期限にブロッキングする。

有限のtimeoutを設定し、`None`が一定回数連続した場合はスマートメーターにコマンドを送信してセッションの疎通を確認することを推奨する。セッションが切断されていれば`MomongaNeedToReopen`が送出される。

```python3
with momonga.Momonga(rbid, pwd, dev) as mo:
    consecutive_timeouts = 0
    while True:
        notif = mo.get_notification(timeout=2400)  # 40 minutes
        if notif is None:
            consecutive_timeouts += 1
            if consecutive_timeouts >= 3:
                mo.get_operation_status()  # raises MomongaNeedToReopen if session is lost
            continue
        consecutive_timeouts = 0
        # process notification
```

# AsyncMomonga
`AsyncMomonga`は`Momonga`の全メソッドを`asyncio`で利用できるラッパークラスである。`Momonga`のブロッキング処理はインスタンスごとに持つスレッドプールで実行されるため、イベントループをブロックしない。プロセスで共有されるデフォルトのexecutorは使わない。

スレッドプールは4つに分かれている。`get_notification()`と`notifications()`、`open()`と`reopen()`、`close()`がそれぞれ専用プールを使い、それ以外のメソッドは汎用プールを使う。リクエストが何本詰まっていても、通知の読み取りもセッションの開閉も待たされないようにするため、また`close()`が、自分が終わらせるべき`open()`や`reopen()`を待つことにならないようにするためである。専用プールはそれぞれワーカーを2本持つ。通知の読み取りを3つ以上同時に走らせると、3つ目からは`timeout`を超えて待つことがある。1本は実行中の呼び出し用、もう1本は、キャンセルされて誰も待っていない呼び出しが次の呼び出しを塞がないための予備。

スレッドプールを停止するのは`async with`文を抜けるときだけである。抜けたあとのインスタンスは再利用できない。

`async with`文に入る途中（接続中）でタスクがキャンセルされたときは、セッションを閉じてからキャンセルが伝わる。`await mo.open()`をキャンセルした場合は接続処理がそのまま続くので、`close()`を呼ぶこと。`await mo.close()`をキャンセルしても、閉じる処理は最後まで続く。

`AsyncMomonga.close()`はスマートメーターとのセッションを閉じるだけで、スレッドプールはそのまま残る。`close()`のあとに`open()`を呼んで使い続けられるのはこのためである。`async with`を使わずに`open()`と`close()`だけで使う場合、スレッドプールはプロセスが終わるまで残るが、ワーカーはアイドル状態なのでプロセスの終了を妨げない。

## Note: awaitをキャンセルしても処理は止まらない
`asyncio.wait_for()`やタスクのキャンセルで待つのをやめても、スレッドプールで動いている`Momonga`の処理は最後まで走り続ける。実行中のSKコマンドを途中で捨てるとWi-SUNモジュールの応答とコマンド列が同期を失うため、キャンセルで途中で止めることはできない。止めるには`close()`でセッションごと終わらせる。

放棄された処理はそのリクエストが終わるまで汎用プールの枠を占有する。占有時間は`Momonga`側の設定で決まる。

- `reopen_delays`を指定していない場合の上限はおおむね`xmit_timeout`と`xmit_retries × recv_timeout`の和。既定値では約7分半。履歴の取得は設定と取得の2リクエストになる。`xmit_timeout`を大きくすればそのぶん延びる
- `reopen_delays`に`repeat()`など終わりのない列を渡している場合、放棄されたリクエストは再接続を繰り返していつまでも終わらない。`close()`を呼べば終わる

占有時間を短くしたい場合は`xmit_timeout`を下げ、`max_workers`（1以上）には余裕を持たせること。終わりのない`reopen_delays`を避ければ、占有時間の上限も有限になる。汎用プールが放棄されたリクエストで埋まっても、`async with`文からの退出は専用スレッドで実行されるので待たされない。

e.g.
```python3
async with momonga.AsyncMomonga(rbid, pwd, dev,
                                reopen_delays=[600.0, 600.0, 600.0]) as mo:
    mo.xmit_timeout = 60  # give up after a minute of blocked transmission
```

`get_notification()`と`notifications()`はこの制限を受けない。1秒以下の単位で読み取りを区切っているため、キャンセルしても次の読み取りはすぐ始められる。読み取り済みの通知は次の呼び出しに引き継がれる。読み取りを同時に走らせた場合など、引き継がれる通知が複数になることもある。誰も読み出さないまま32件を超えると古いものから捨てられ、警告がログに出る。

## momonga.AsyncMomonga(rbid: str, pwd: str, dev: str, baudrate: int = 115200, reset_dev: bool = True, reopen_delays: Iterable[float] | Callable[[], Iterable[float]] | None = None, max_workers: int = 4, scan_retries: int = 3, join_retries: int = 3, *, require_encryption: bool = False)
AsyncMomongaクラスのインスタンス化。`max_workers`以外の引数は`Momonga`と同じ。
### Arguments
- max_workers: 汎用プールのワーカー数。通知の読み取りとセッションの開閉は専用スレッドで動くのでこの数には含まれない。リクエストは内部で直列化されるため増やしても速くはならない。既定値は4（実行中のリクエスト1本と、放棄されたリクエストのための予備3本）

`momonga.xmit_retries`、`momonga.recv_timeout`、`momonga.xmit_timeout`、`momonga.internal_xmit_interval`は`AsyncMomonga`のインスタンスにもそのまま設定できる。`momonga.is_open`、`momonga.energy_unit`、`momonga.energy_coefficient`、`momonga.lqi`、`momonga.rssi`は読み取りのみ。

`async with`文による使用を推奨する。

```python3
import asyncio
import momonga

async def main():
    async with momonga.AsyncMomonga(rbid, pwd, dev) as mo:
        power = await mo.get_instantaneous_power()
        print('no data' if power is None else f'{power}W')

asyncio.run(main())
```

## async AsyncMomonga.notifications(timeout: int | float = 60)
通知を非同期ジェネレータとして受け取る。`timeout`秒待って通知がない場合は次の待機に入る（`None`は返さない）。セッションが終わったことがわかると、`get_notification()`と同じ例外を送出して終了する。

タイムアウトは呼び出し側に知らされないので、電波途絶のような無音の切断には気づけない。気づく必要があるときは、下記の`get_notification(timeout=...)`を使い、`None`が続いたらリクエストを発行して疎通を確かめること。

```python3
async def main():
    async with momonga.AsyncMomonga(rbid, pwd, dev) as mo:
        async for notif in mo.notifications(timeout=2400):
            print(notif)
```

## async AsyncMomonga.get_notification(timeout: int | float | None = None)
スマートメーターからの通知を受け取る。タイムアウト時は`None`を返す。同期版と違い、受信した通知が壊れていても`timeout`まで待ち続ける。待っているあいだにセッションが終わったときは`None`ではなく例外になり、`close()`によるものなら`MomongaRuntimeError`、セッションが失われたのなら`MomongaNeedToReopen`を送出する。

## Other Methods
`Momonga`の全メソッドに対応する`async`版が定義されている。`await mo.メソッド名()`の形式で呼び出せる。

# Compatibility
v1.0.0から、このREADMEにある名前、引数、戻り値、例外は、バージョン番号の1つ目が変わるまで互換性を保つ。

- 番号の2つ目が上がるときは、名前、引数、辞書のキー、例外のクラスが加わることがある。時間と回数の既定値が変わることと、サポートの終わったPythonへの対応をやめることもある。
- 番号の3つ目が上がるときは、誤りの訂正によって結果が変わることがある。
- ログや例外の文面、内部の仕組み、このREADMEにない名前は対象外。

約束の全文は[Development](https://github.com/nbtk/momonga/blob/main/docs/development.md)にある。

# Feedback
イシュー報告、プルリクエスト、コメント等、なんでもよいのでフィードバックを歓迎する。星をもらうと開発が活発になる。<br>
Questions, suggestions, and comments are welcome! Please feel free to write in English.

# Credits
This project was originally developed during my time at BitMeister Inc., with support and resources generously provided by the company. I am really thankful for the people and the environment that helped make it happen. It is now maintained independently.
