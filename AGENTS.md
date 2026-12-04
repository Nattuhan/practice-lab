# Repository Instructions

- 検証・開発用の展開済みアプリは必ず1つまでに保つ。新しい検証用アプリを作る前に既存を確認し、不要になった旧版や署名後の重複コピーはゴミ箱へ移す。検証ごとの大型アプリ蓄積でディスクを占有しない。通常版 `/Applications/PracticeLab.app` と利用者データは整理対象にしない。

- 不具合修正では [不具合修正の原則](docs/engineering-principles.md) を読み、従う。曲ごとのハードコードは禁止する。曲名・曲ID・固定時刻による例外や専用補正データで解析不具合を回避せず、音源と解析結果に基づく共通処理で修正する。原因未確認の推測による変更を入れない。
- 拍・BPM・クリックを変える修正では [回帰確認手順](docs/timing-regression-workflow.md) に従う。利用者の保存結果へ反映する前に、報告曲と影響を受けうる既存の対照曲を隔離して元音源から再解析し、差分を検査する。対照曲に説明できない差分が出た場合は、結果の置換や基準の更新を止める。

- Cloudflare/R2への配信、同期、UI・静的ビューア変更では、リポジトリ内の `$practice-lab-r2-sync` スキルを使用する。
- PracticeLabのバージョン変更、デスクトップリリース作成、GitHub Release公開、ローカルアプリ更新、自動更新の検証では、リポジトリ内の `$practice-lab-release` スキルを使用する。ローカルの動作確認用更新だけではバージョンを上げない。
- Cloudflare/R2への同期は、ユーザーが明示的に依頼した場合だけ実行する。UI変更、アプリ更新、パート音源の生成・再生成だけを理由に、自動で同期を追加しない。
- When Cloudflare/R2 publication is explicitly requested, follow the incremental sync skill and run:
  - `.venv\Scripts\python.exe scripts\export_static.py`
  - `.venv\Scripts\python.exe scripts\sync_r2.py`
- Treat `warning: R2 CORS was not updated: AccessDenied` as non-blocking when uploads complete; it means the token lacks CORS-write permission, not that asset upload failed.
- Do not commit generated runtime assets under `public/audio/`, `public/video/`, `public/results/`, `public/score/`, or `public/stems/`.
