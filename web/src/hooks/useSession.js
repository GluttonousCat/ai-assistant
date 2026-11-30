import { useEffect, useState } from 'react'
import { platformApi, auth } from '../platformApi'

// Persistent login session check
export default function useSession() {
  const [user, setUser] = useState(null)
  const [checked, setChecked] = useState(false)

  useEffect(() => {
    const saved = auth.getUser()
    const token = auth.getToken()
    if (saved && token) {
      platformApi
        .me()
        .then((me) => setUser({ ...saved, ...me }))
        // An expired token is already cleared in lib/http.js; a short outage of the
        // service or the database must not log the user out as well.
        .catch(() => setUser(saved))
        .finally(() => setChecked(true))
    } else {
      setChecked(true)
    }
  }, [])

  return { user, checked, setUser }
}
