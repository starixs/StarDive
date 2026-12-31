#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

/// Classification of an existing macOS Login Keychain generic password item's
/// ACL without ever reading its secret bytes or triggering SecurityAgent UI.
typedef NS_ENUM(NSInteger, FreefallLegacyKeychainOwnership) {
    FreefallLegacyKeychainOwnershipNotFound = 0,
    /// Item exists and both its decrypt ACL (`ACLAuthorizationDecrypt`) trusts
    /// `/usr/bin/security` and its partition list (`ACLAuthorizationPartitionID`)
    /// includes `apple-tool:` (created by `/usr/bin/security -i` in v0.0.30 and
    /// earlier). While the default Keychain is unlocked, `/usr/bin/security` can
    /// read and delete this item silently without prompting the user.
    FreefallLegacyKeychainOwnershipLegacySecurityCLI = 1,
    /// Item exists and is NOT owned by `/usr/bin/security` (already migrated to
    /// strict app-owned ACL, or owned by another app).
    FreefallLegacyKeychainOwnershipAppOwnedOrOther = 2,
    /// Failed to inspect item ownership.
    FreefallLegacyKeychainOwnershipError = 3,
};

/// Non-interactively checks whether a default macOS Keychain exists and is
/// currently unlocked (`kSecUnlockStateStatus`). Never prompts UI.
BOOL FreefallIsDefaultKeychainUnlocked(BOOL * _Nullable outHasDefaultKeychain);

/// Non-interactively inspects the ACL of a generic password item (`service`,
/// `account`) via `kSecReturnRef` + `SecKeychainItemCopyAccess` without reading
/// secret data or prompting UI.
FreefallLegacyKeychainOwnership FreefallInspectLegacyKeychainOwnership(
    NSString *service,
    NSString *account
);

NS_ASSUME_NONNULL_END
