# Repository Instructions

- 検証・開発用の展開済みアプリは必ず1つまでに保つ。新しい検証用アプリを作る前に既存を確認し、不要になった旧版や署名後の重複コピーはゴミ箱へ移す。検証ごとの大型アプリ蓄積でディスクを占有しない。通常版 `/Applications/PracticeLab.app` と利用者データは整理対象にしない。

- 不具合修正では [不具合修正の原則](docs/engineering-principles.md) を読み、従う。曲ごとのハードコードは禁止する。曲名・曲ID・固定時刻による例外や専用補正データで解析不具合を回避せず、音源と解析結果に基づく共通処理で修正する。原因未確認の推測による変更を入れない。
- 拍・BPM・クリックを変える修正では [回帰確認手順](docs/timing-regression-workflow.md) に従う。利用者の保存結果へ反映する前に、報告曲と影響を受けうる既存の対照曲を隔離して元音源から再解析し、差分を検査する。対照曲に説明できない差分が出た場合は、結果の置換や基準の更新を止める。

- PracticeLabのバージョン変更、デスクトップリリース作成、GitHub Release公開、ローカルアプリ更新、自動更新の検証では、リポジトリ内の `$practice-lab-release` スキルを使用する。ローカルの動作確認用更新だけではバージョンを上げない。
- 利用者のライブラリ（曲・フォルダ）を外部から追加・編集する場合は、通常版・Dev版が起動中か確認して競合を防ぎ、完了後に `manifest.json` と `folders.json` の整合性を確認する。ユーザーが明示的に削除を指示していない曲やフォルダを推測で削除しない。
- Do not commit generated runtime assets under `public/audio/`, `public/video/`, `public/results/`, `public/score/`, or `public/stems/`.
