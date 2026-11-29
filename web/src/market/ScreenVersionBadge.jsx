import { isVisibleVersion, visibleVersion } from './screenVersion'
import './screenVersion.css'

export default function ScreenVersionBadge({ version }) {
  if (!isVisibleVersion(version)) return null
  return <span className="screen-version screen-version-release" title={`筛选策略 · ${visibleVersion}`}>{visibleVersion}</span>
}
