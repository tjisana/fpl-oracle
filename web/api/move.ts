/** What to do before the next deadline, from the latest pipeline run. */
import { endpoint } from '../server/handler.js'
import { loadMove } from '../server/load.js'

export default endpoint(() => loadMove())
