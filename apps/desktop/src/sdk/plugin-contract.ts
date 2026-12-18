// The plugin authoring contract types; the SDK barrel re-exports them.

export type { ClearProfileBackendInput, SetProfileBackendInput } from './profile-backend'

export type {
  HermesPlugin,
  PetMessageTone,
  PetSayOptions,
  PluginAppActionId,
  PluginAppActionInfo,
  PluginContext,
  PluginContribution,
  PluginFileEntry,
  PluginFiles,
  PluginFilesResult,
  PluginFolder,
  PluginNativeNotificationInput,
  PluginNotificationAction,
  PluginOs,
  PluginPet,
  PluginPreview,
  PluginRequest,
  PluginRequestDeclined,
  PluginRequestHandler,
  PluginRestOptions,
  PluginReviewBinding,
  PluginRunActionResult,
  PluginSettingsPage,
  PluginSettingsSubpage,
  PluginStorage,
  ReviewAuthorityIdentity,
  ReviewBindingSnapshot,
  ReviewDirectiveOrigin
} from '@/contrib/plugin'

export type { PluginWorkspaceOptions } from '@/contrib/types'
