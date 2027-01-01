[Momonga](../README.md) / Development

# Development
## 互換性
v1.0.0から、次のことを約束する。

### 版の番号
番号は`1.2.3`のように3つの部分からなる。

| 部分 | 上げるとき |
|---|---|
| 1つ目 | 互換性のない変更をしたとき |
| 2つ目 | 機能を加えたとき、仕様書の新しい版に対応したとき、調整用の既定値を変えたとき |
| 3つ目 | 誤りを直したとき |

### 約束すること
[README](../README.md)に書いてあることは、番号の1つ目が変わるまで互換性を保つ。具体的には次のとおり。

- `Momonga`と`AsyncMomonga`のメソッド、プロパティ、属性の名前と意味
- 引数の名前、順序、意味と、省略したときの動作（下の「調整用の既定値」を除く）
- 戻り値の型、単位、辞書のキー、READMEが値として挙げている文字列と、`None`になる条件
- どの場合にどの例外を送出するかと、例外の継承関係
- `EchonetPropertyCode`と`EchonetServiceCode`の名前と値
- READMEに挙げたロガー

なくすものは、先に非推奨にする。非推奨のあいだは`DeprecationWarning`を出しながら動き、番号の1つ目が上がるときに削除する。

### 調整用の既定値
時間と回数の既定値は、よりよい値が分かれば番号の2つ目を上げて変えることがある。値を固定したいときは自分で指定する。指定した値の意味は変わらない。

- `recv_timeout`、`xmit_retries`、`xmit_timeout`、`internal_xmit_interval`
- `scan_retries`、`join_retries`
- `AsyncMomonga`の`max_workers`と、`AsyncMomonga.notifications()`の`timeout`

### いつでも加わりうるもの
次のものが加わることは、互換性のない変更とはみなさない。

- メソッド、プロパティと、省略できる引数（既存の引数の後ろに加える）
- `EchonetPropertyCode`と`EchonetServiceCode`のメンバー。`int`で返していた未知のEPCがメンバーになっても、どちらも整数なので、比較や辞書の検索の結果は変わらない
- 通知の辞書のキー
- 例外のクラス。すべて`MomongaError`を継承する。既存の例外を細かく分けるときは、その例外のサブクラスにする

### 約束しないこと
- ログの文面、水準、行の順序と、例外のメッセージの文面
- READMEに書いていない名前。`_`で始まる名前、`momonga.momonga_sk_wrapper`などの内部のモジュール、`Momonga.session_manager`、`EchonetProperty`、`EchonetPropertyWithData`がこれにあたる
- Wi-SUNモジュールに送るコマンドと、電文を送る順序、回数、間隔
- 内部のスレッドの数と名前
- 確認していないスマートメーターやWi-SUNモジュールで動くこと。確認した機器は[README](../README.md#tested-devices)にある

### 誤りの訂正
READMEや仕様書と違う動作は誤りとして直し、番号の3つ目を上げる。誤った値を返していたところが`None`や例外に変わることもある。結果が変わる訂正は、リリースノートに書く。

仕様書と違うことを承知のうえでそうしている点はREADMEに書いてある。今は`recv_timeout`の既定値がこれにあたり、これは誤りとして扱わない。

### Pythonの版
セキュリティ修正の提供が終わったPythonは、番号の2つ目を上げるときに対応をやめることがある。そのPythonの`pip`は、対応している最後の版のMomongaを選ぶ。

## テスト
```shell
$ pip install -e . ruff mypy 'pyright[nodejs]' types-pyserial
$ python -m unittest tests/test_*.py
$ ruff check --target-version py311 --select F,E4,E7,E9,W,B,UP --ignore UP031 momonga/
$ mypy --strict momonga/
$ pyright
```
GitHub Actionsは、プルリクエストと`main`へのpushのたびに同じ検査をする。テストはLinuxのPython 3.11から3.14と、WindowsとmacOSのPython 3.14で動かす。型の検査では、ビルドしたパッケージを利用者の立場で使い、正しい使い方が通ることと、誤った使い方が報告されることも確かめる。

ここまでの検査に機器はいらない。`tests/_fake_module.py`が、Wi-SUNモジュールとスマートメーターの代わりをする。

実機での確認には`tests/test.py`、`tests/test_async.py`、`tests/test_getters.py`、`tests/test_notification.py`を使う。次の環境変数を設定して1つずつ実行する。設定がないとき、後の3つのテストは飛ばされる。

- `MOMONGA_ROUTEB_ID`: BルートID
- `MOMONGA_ROUTEB_PASSWORD`: Bルートパスワード
- `MOMONGA_DEV_PATH`: デバイスファイルへのパス

`tests/test_documented_api_unit.py`は、公開している名前がREADMEにあることを確かめる。名前を加えたらREADMEに書く。約束しないなら、この文書の「約束しないこと」と、このテストの一覧に加える。

## ソースの構成
| モジュール | 役割 |
|---|---|
| `momonga.py` | `Momonga`。要求と応答、通知、再接続 |
| `momonga_async.py` | `AsyncMomonga`。`Momonga`をスレッドで動かす |
| `momonga_session_manager.py` | PANAセッションの確立、終了、再参加と、送信してよいかの管理 |
| `momonga_sk_wrapper.py` | シリアルポートの読み書きとSKコマンド |
| `momonga_device.py` | Wi-SUNモジュールの機種による違い |
| `momonga_response.py` | SKコマンドの応答とイベントの読み取り |
| `momonga_echonet_data.py` | プロパティの値の読み取りと組み立て |
| `momonga_echonet_enum.py` | EPC、ESVなどの定数 |
| `momonga_exception.py` | 例外 |

照合した仕様書の版は[README](../README.md#note)にある。新しい版に対応したらそこを直し、リリースノートにも書く。

## リリース
GitHubでリリースを公開すると、`.github/workflows/release.yml`がテストをしてからパッケージをビルドし、PyPIに公開する。途中で承認を求められることはない。一度PyPIに公開した番号は、取り下げても二度と使えない。

タグの名前は`v1.0.0`のように番号の前に`v`を付けたもので、リリースの題名も同じにする。タグは確認を済ませたコミットに付け、公開したあとは動かさない。

1. 上の規則で番号を決め、`setup.py`の`VERSION`を変えてコミットする。
2. リリースするコミットをpushし、GitHub ActionsのTestがすべて成功したことを確かめる。
3. 実機で確認する。
4. そのコミットを空のディレクトリに展開してビルドし、内容を確かめる。新しい環境にwheelをインストールし、`import momonga`ができることも確かめる。
   ```shell
   $ git archive <コミット> | tar -x -C <展開先>
   $ cd <展開先>
   $ python -m build
   $ python -m twine check dist/*
   ```
5. リリースノートをリポジトリの外のファイルに書く。見出しは前の版にならい、動いているプログラムの結果が変わりうる変更は`## Breaking Changes`か`## Upgrade Notes`にまとめる。
6. その番号がGitHubにもPyPIにもないことを確かめ、リリースを公開する。
   ```shell
   $ gh release create v<番号> --target <コミットの完全なハッシュ> --title v<番号> --notes-file <リリースノート>
   ```
7. Actionsの公開が成功し、`pip install momonga==<番号>`でインストールできることを確かめる。
