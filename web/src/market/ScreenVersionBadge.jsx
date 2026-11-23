import labels from '../../../skills/trend/screen_versions.json'
import './screenVersion.css'

export default function ScreenVersionBadge({ version }) {
  const label = version ? (Object.hasOwn(labels, version) ? labels[version] : '其他版本') : '版本未记录'
  return <span className={`screen-version${label === 'V4' ? ' screen-version-v4' : ''}`}
    title={version ? `筛选策略 · ${version}` : '这份记录未保存筛选版本'}>{label}</span>
}
