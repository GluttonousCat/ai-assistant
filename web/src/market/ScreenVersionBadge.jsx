import labels from '../../../skills/trend/screen_versions.json'
import './screenVersion.css'

export default function ScreenVersionBadge({ version, title = '筛选策略' }) {
  const label = version ? (Object.hasOwn(labels, version) ? labels[version] : '其他版本') : '版本未记录'
  return <span className={`screen-version${label.startsWith('v1.') ? ' screen-version-release' : ''}`}
    title={version ? `${title} · ${version}` : '这份记录未保存筛选版本'}>{label}</span>
}
