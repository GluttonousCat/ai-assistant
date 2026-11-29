import labels from '../../../skills/trend/screen_versions.json' with { type: 'json' }

export const visibleVersion = 'v1.6'
export const isVisibleVersion = (version) => version === visibleVersion || labels[version] === visibleVersion
