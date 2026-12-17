// Worker の入口。worksheet_js.mjs は公開の手順（claude-worksheet deploy）が lib/worksheet.js から作る（リポジトリには置かない）
import PAGE_JS from "./worksheet_js.mjs";
import { makeWorker } from "./worker.mjs";

export default makeWorker(PAGE_JS);
