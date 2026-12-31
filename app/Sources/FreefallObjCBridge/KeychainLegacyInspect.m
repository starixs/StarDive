#import "KeychainLegacyInspect.h"
#import <LocalAuthentication/LocalAuthentication.h>
#import <Security/Security.h>

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"

static BOOL FreefallPartitionDescriptionContainsAppleTool(NSString *hexDesc) {
    const char *src = hexDesc.UTF8String;
    if (src == NULL) {
        return NO;
    }
    size_t utf8Len = strlen(src);
    if (utf8Len < 2 || (utf8Len % 2) != 0 || utf8Len > 65536) {
        return NO;
    }
    NSUInteger byteLen = (NSUInteger)(utf8Len / 2);
    NSMutableData *plistData = [NSMutableData dataWithLength:byteLen];
    uint8_t *dst = (uint8_t *)plistData.mutableBytes;
    for (NSUInteger i = 0; i < byteLen; i++) {
        char hi = src[i * 2];
        char lo = src[i * 2 + 1];
        uint8_t hiVal = 0, loVal = 0;
        if (hi >= '0' && hi <= '9') hiVal = (uint8_t)(hi - '0');
        else if (hi >= 'a' && hi <= 'f') hiVal = (uint8_t)(hi - 'a' + 10);
        else if (hi >= 'A' && hi <= 'F') hiVal = (uint8_t)(hi - 'A' + 10);
        else return NO;

        if (lo >= '0' && lo <= '9') loVal = (uint8_t)(lo - '0');
        else if (lo >= 'a' && lo <= 'f') loVal = (uint8_t)(lo - 'a' + 10);
        else if (lo >= 'A' && lo <= 'F') loVal = (uint8_t)(lo - 'A' + 10);
        else return NO;

        dst[i] = (uint8_t)((hiVal << 4) | loVal);
    }
    NSError *plistError = nil;
    id plist = [NSPropertyListSerialization propertyListWithData:plistData
                                                         options:NSPropertyListImmutable
                                                          format:NULL
                                                           error:&plistError];
    if (![plist isKindOfClass:[NSDictionary class]]) {
        return NO;
    }
    id partitions = ((NSDictionary *)plist)[@"Partitions"];
    if (![partitions isKindOfClass:[NSArray class]]) {
        return NO;
    }
    for (id entry in (NSArray *)partitions) {
        if ([entry isKindOfClass:[NSString class]] &&
            [(NSString *)entry isEqualToString:@"apple-tool:"]) {
            return YES;
        }
    }
    return NO;
}

BOOL FreefallIsDefaultKeychainUnlocked(BOOL * _Nullable outHasDefaultKeychain) {
    SecKeychainRef keychain = NULL;
    OSStatus copyStatus = SecKeychainCopyDefault(&keychain);
    if (copyStatus != errSecSuccess || keychain == NULL) {
        if (outHasDefaultKeychain != NULL) {
            *outHasDefaultKeychain = NO;
        }
        return NO;
    }
    if (outHasDefaultKeychain != NULL) {
        *outHasDefaultKeychain = YES;
    }
    SecKeychainStatus status = 0;
    OSStatus getStatus = SecKeychainGetStatus(keychain, &status);
    CFRelease(keychain);
    if (getStatus != errSecSuccess) {
        return NO;
    }
    return (status & kSecUnlockStateStatus) != 0;
}

FreefallLegacyKeychainOwnership FreefallInspectLegacyKeychainOwnership(
    NSString *service,
    NSString *account
) {
    if (service.length == 0 || account.length == 0) {
        return FreefallLegacyKeychainOwnershipError;
    }

    LAContext *context = [[LAContext alloc] init];
    context.interactionNotAllowed = YES;

    NSDictionary *query = @{
        (__bridge id)kSecClass: (__bridge id)kSecClassGenericPassword,
        (__bridge id)kSecAttrService: service,
        (__bridge id)kSecAttrAccount: account,
        (__bridge id)kSecReturnRef: @YES,
        (__bridge id)kSecMatchLimit: (__bridge id)kSecMatchLimitOne,
        (__bridge id)kSecUseAuthenticationContext: context,
    };

    CFTypeRef refOut = NULL;
    OSStatus matchStatus = SecItemCopyMatching((__bridge CFDictionaryRef)query, &refOut);
    if (matchStatus == errSecItemNotFound) {
        if (refOut != NULL) {
            CFRelease(refOut);
        }
        return FreefallLegacyKeychainOwnershipNotFound;
    }
    if (matchStatus != errSecSuccess || refOut == NULL) {
        if (refOut != NULL) {
            CFRelease(refOut);
        }
        return FreefallLegacyKeychainOwnershipError;
    }

    SecKeychainItemRef itemRef = (SecKeychainItemRef)refOut;
    SecAccessRef access = NULL;
    OSStatus accessStatus = SecKeychainItemCopyAccess(itemRef, &access);
    CFRelease(itemRef);
    if (accessStatus != errSecSuccess || access == NULL) {
        if (access != NULL) {
            CFRelease(access);
        }
        return FreefallLegacyKeychainOwnershipError;
    }

    CFArrayRef aclList = NULL;
    OSStatus listStatus = SecAccessCopyACLList(access, &aclList);
    CFRelease(access);
    if (listStatus != errSecSuccess || aclList == NULL) {
        if (aclList != NULL) {
            CFRelease(aclList);
        }
        return FreefallLegacyKeychainOwnershipError;
    }

    BOOL trustsSecurityCLI = NO;
    BOOL hasAppleToolPartition = NO;

    CFIndex count = CFArrayGetCount(aclList);
    for (CFIndex i = 0; i < count; i++) {
        SecACLRef acl = (SecACLRef)CFArrayGetValueAtIndex(aclList, i);
        if (acl == NULL) {
            continue;
        }
        CFArrayRef authsRef = SecACLCopyAuthorizations(acl);
        if (authsRef == NULL) {
            continue;
        }
        NSArray *auths = CFBridgingRelease(authsRef);
        BOOL isDecrypt = [auths containsObject:(__bridge id)kSecACLAuthorizationDecrypt];
        BOOL isPartition = [auths containsObject:(__bridge id)kSecACLAuthorizationPartitionID];
        if (!isDecrypt && !isPartition) {
            continue;
        }

        CFArrayRef appsRef = NULL;
        CFStringRef descRef = NULL;
        SecKeychainPromptSelector promptSelector = 0;
        OSStatus contentsStatus = SecACLCopyContents(acl, &appsRef, &descRef, &promptSelector);
        if (contentsStatus != errSecSuccess) {
            if (appsRef != NULL) CFRelease(appsRef);
            if (descRef != NULL) CFRelease(descRef);
            continue;
        }

        if (isPartition && descRef != NULL) {
            NSString *descStr = (__bridge NSString *)descRef;
            if (FreefallPartitionDescriptionContainsAppleTool(descStr)) {
                hasAppleToolPartition = YES;
            }
        }

        if (isDecrypt && appsRef != NULL) {
            CFIndex appCount = CFArrayGetCount(appsRef);
            for (CFIndex j = 0; j < appCount; j++) {
                SecTrustedApplicationRef ta = (SecTrustedApplicationRef)CFArrayGetValueAtIndex(appsRef, j);
                if (ta == NULL) {
                    continue;
                }
                CFDataRef dataRef = NULL;
                if (SecTrustedApplicationCopyData(ta, &dataRef) == errSecSuccess && dataRef != NULL) {
                    NSData *data = CFBridgingRelease(dataRef);
                    NSUInteger len = data.length;
                    const uint8_t *bytes = (const uint8_t *)data.bytes;
                    while (len > 0 && bytes[len - 1] == 0) {
                        len--;
                    }
                    NSString *path = [[NSString alloc] initWithBytes:bytes
                                                              length:len
                                                            encoding:NSUTF8StringEncoding];
                    if ([path isEqualToString:@"/usr/bin/security"]) {
                        trustsSecurityCLI = YES;
                    }
                }
            }
        }

        if (appsRef != NULL) CFRelease(appsRef);
        if (descRef != NULL) CFRelease(descRef);
    }

    CFRelease(aclList);

    if (trustsSecurityCLI && hasAppleToolPartition) {
        return FreefallLegacyKeychainOwnershipLegacySecurityCLI;
    }
    return FreefallLegacyKeychainOwnershipAppOwnedOrOther;
}

#pragma clang diagnostic pop
