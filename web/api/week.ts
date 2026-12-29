/** The gameweek calendar, which screen to open on, and how ready the picks are. */
import { endpoint } from '../server/handler.js'
import { loadWeek } from '../server/load.js'

export default endpoint(() => loadWeek())
