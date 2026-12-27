#import "Sources.h"
#import <Photos/Photos.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>

@interface Sources () <UIDocumentPickerDelegate>
@property (nonatomic, copy) NSString *pickerKey;
@property (nonatomic, weak) UIDocumentPickerViewController *picker;
@end

@implementation Sources

- (NSString *)key {
    return [@"Sources." stringByAppendingString:self.account ?: @""];
}

- (NSArray<NSDictionary *> *)entries {
    return [NSUserDefaults.standardUserDefaults arrayForKey:self.key] ?: @[];
}

- (void)save:(NSArray *)entries {
    [NSUserDefaults.standardUserDefaults setObject:entries forKey:self.key];
    if (self.changed) self.changed();
}

- (void)add:(NSString *)title album:(NSString *)album folder:(NSURL *)folder bookmark:(NSData *)bookmark {
    NSMutableArray *entries = self.entries.mutableCopy;
    NSMutableSet *names = [NSMutableSet set];
    for (NSDictionary *entry in entries) {
        if ([entry[@"album"] isEqual:album] || [entry[@"folder"] isEqual:folder.path]) {
            if (bookmark) {
                NSMutableDictionary *updated = entry.mutableCopy;
                updated[@"bookmark"] = bookmark;
                entries[[entries indexOfObject:entry]] = updated;
            }
            [self save:entries];
            return;
        }
        [names addObject:[entry[@"name"] lowercaseString]];
    }
    NSString *base = [title stringByReplacingOccurrencesOfString:@"/" withString:@"-"];
    if (!base.length || [base isEqual:@"."] || [base isEqual:@".."]) base = album ? @"Album" : @"Folder";
    NSString *name = base;
    for (int i = 2; [names containsObject:name.lowercaseString]; i++) {
        name = [NSString stringWithFormat:@"%@ (%d)", base, i];
    }
    NSMutableDictionary *entry = [@{@"name": name, @"id": NSUUID.UUID.UUIDString} mutableCopy];
    if (album) entry[@"album"] = album;
    else {
        entry[@"folder"] = folder.path;
        entry[@"bookmark"] = bookmark;
    }
    [entries addObject:entry];
    [self save:entries];
}

static void Present(UIViewController *vc, UIAlertController *alert) {
    [alert addAction:[UIAlertAction actionWithTitle:alert.actions.count ? @"Cancel" : @"OK"
                                             style:UIAlertActionStyleCancel handler:nil]];
    [vc presentViewController:alert animated:YES completion:nil];
}

- (void)chooseFolder:(UIViewController *)vc {
    UIDocumentPickerViewController *picker = [[UIDocumentPickerViewController alloc]
        initForOpeningContentTypes:@[UTTypeFolder] asCopy:NO];
    self.pickerKey = self.key;
    self.picker = picker;
    picker.delegate = self;
    [vc presentViewController:picker animated:YES completion:nil];
}

- (void)documentPicker:(UIDocumentPickerViewController *)controller didPickDocumentsAtURLs:(NSArray<NSURL *> *)urls {
    if (controller != self.picker || ![self.pickerKey isEqual:self.key]) return;
    NSURL *folder = urls.firstObject;
    NSError *error = nil;
    NSData *bookmark = nil;
    if ([folder startAccessingSecurityScopedResource]) {
        bookmark = [folder bookmarkDataWithOptions:NSURLBookmarkCreationMinimalBookmark
                   includingResourceValuesForKeys:nil relativeToURL:nil error:&error];
        [folder stopAccessingSecurityScopedResource];
    }
    if (bookmark) {
        [self add:folder.lastPathComponent album:nil folder:folder bookmark:bookmark];
    } else {
        UIViewController *vc = controller.presentingViewController;
        void (^show)(void) = ^{
            Present(vc, [UIAlertController alertControllerWithTitle:@"Could not save folder"
                message:error.localizedDescription ?: @"Choose a folder you can access."
                preferredStyle:UIAlertControllerStyleAlert]);
        };
        if (controller.transitionCoordinator) {
            [controller.transitionCoordinator animateAlongsideTransition:nil completion:^(id<UIViewControllerTransitionCoordinatorContext> context) { show(); }];
        } else show();
    }
}

- (void)chooseAlbum:(UIViewController *)vc {
    NSString *key = self.key;
    [PHPhotoLibrary requestAuthorizationForAccessLevel:PHAccessLevelReadWrite handler:^(PHAuthorizationStatus status) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (![key isEqual:self.key] || !vc.viewIfLoaded.window) return;
            BOOL allowed = status == PHAuthorizationStatusAuthorized || status == PHAuthorizationStatusLimited;
            NSString *message = allowed ? nil : @"Allow Photos access in Settings to choose an album.";
            if (status == PHAuthorizationStatusLimited) message = @"Only photos shared with this app are available.";
            UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"Choose Album" message:message preferredStyle:UIAlertControllerStyleAlert];
            if (allowed) {
                for (NSNumber *type in @[@(PHAssetCollectionTypeAlbum), @(PHAssetCollectionTypeSmartAlbum)]) {
                    PHFetchResult *albums = [PHAssetCollection fetchAssetCollectionsWithType:type.integerValue subtype:PHAssetCollectionSubtypeAny options:nil];
                    for (PHAssetCollection *album in albums) {
                        NSString *title = album.localizedTitle ?: @"Album";
                        NSString *identifier = album.localIdentifier;
                        [alert addAction:[UIAlertAction actionWithTitle:title style:UIAlertActionStyleDefault handler:^(UIAlertAction *action) {
                            if ([key isEqual:self.key]) [self add:title album:identifier folder:nil bookmark:nil];
                        }]];
                    }
                }
                if (!alert.actions.count) alert.message = @"No albums available. Check Photos access in Settings.";
            }
            Present(vc, alert);
        });
    }];
}

- (void)manage:(UIViewController *)vc {
    NSString *key = self.key;
    NSArray *entries = self.entries;
    UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"Remove Source"
        message:entries.count ? @"Removing a source does not delete its files." : @"No sources added."
        preferredStyle:UIAlertControllerStyleAlert];
    for (NSDictionary *entry in entries) {
        NSString *title = [NSString stringWithFormat:@"%@: %@", entry[@"album"] ? @"Album" : @"Folder", entry[@"name"]];
        [alert addAction:[UIAlertAction actionWithTitle:title style:UIAlertActionStyleDestructive handler:^(UIAlertAction *action) {
            if (![key isEqual:self.key]) return;
            NSMutableArray *remaining = self.entries.mutableCopy;
            [remaining removeObject:entry];
            [self save:remaining];
        }]];
    }
    Present(vc, alert);
}

static void ScanFolder(NSDictionary *source, NSMutableArray *items, NSMutableOrderedSet *warnings) {
    BOOL stale = NO;
    NSURL *root = [NSURL URLByResolvingBookmarkData:source[@"bookmark"] options:NSURLBookmarkResolutionWithoutUI
                                     relativeToURL:nil bookmarkDataIsStale:&stale error:nil];
    NSString *name = source[@"name"];
    if (![root startAccessingSecurityScopedResource]) {
        [warnings addObject:[NSString stringWithFormat:@"%@ unavailable. Choose the folder again.", name]];
        return;
    }
    if (stale) [warnings addObject:[NSString stringWithFormat:@"Choose %@ again to renew access.", name]];
    NSArray *keys = @[NSURLIsRegularFileKey, NSURLIsSymbolicLinkKey, NSURLContentModificationDateKey, NSURLFileSizeKey];
    NSString *warning = [NSString stringWithFormat:@"Some files in %@ could not be scanned.", name];
    NSDirectoryEnumerator *files = [NSFileManager.defaultManager enumeratorAtURL:root includingPropertiesForKeys:keys
        options:NSDirectoryEnumerationSkipsHiddenFiles errorHandler:^BOOL(NSURL *url, NSError *error) {
            [warnings addObject:warning];
            return YES;
        }];
    if (!files) [warnings addObject:warning];
    NSUInteger depth = root.pathComponents.count;
    for (NSURL *url in files) @autoreleasepool {
        NSDictionary *values = [url resourceValuesForKeys:keys error:nil];
        if (![values[NSURLIsRegularFileKey] isKindOfClass:NSNumber.class]) { [warnings addObject:warning]; continue; }
        if (![values[NSURLIsRegularFileKey] boolValue] || [values[NSURLIsSymbolicLinkKey] isEqual:@YES]) continue;
        NSArray *parts = url.pathComponents;
        if (parts.count <= depth) { [warnings addObject:warning]; continue; }
        NSString *relative = [NSString pathWithComponents:[parts subarrayWithRange:NSMakeRange(depth, parts.count - depth)]];
        NSString *path = [name stringByAppendingPathComponent:relative];
        NSDate *date = values[NSURLContentModificationDateKey];
        if (![date isKindOfClass:NSDate.class]) { [warnings addObject:warning]; continue; }
        NSString *version = [NSString stringWithFormat:@"%@:%@:%@:%.17g", source[@"id"], path,
            values[NSURLFileSizeKey], date.timeIntervalSinceReferenceDate];
        [items addObject:@{@"name": url.lastPathComponent, @"path": path, @"version": version, @"url": url, @"root": root}];
    }
    [root stopAccessingSecurityScopedResource];
}

static void ScanAlbum(NSDictionary *source, NSMutableArray *items, NSMutableOrderedSet *warnings) {
    PHAuthorizationStatus status = [PHPhotoLibrary authorizationStatusForAccessLevel:PHAccessLevelReadWrite];
    if (status == PHAuthorizationStatusLimited) [warnings addObject:@"Photos access is limited. Some items may be missing."];
    else if (status != PHAuthorizationStatusAuthorized) {
        [warnings addObject:@"Allow Photos access in Settings to scan albums."];
        return;
    }
    PHAssetCollection *album = [PHAssetCollection fetchAssetCollectionsWithLocalIdentifiers:@[source[@"album"]] options:nil].firstObject;
    if (!album) {
        [warnings addObject:[NSString stringWithFormat:@"Album unavailable: %@", source[@"name"]]];
        return;
    }
    for (PHAsset *asset in [PHAsset fetchAssetsInAssetCollection:album options:nil]) @autoreleasepool {
        NSUInteger index = 0;
        BOOL found = NO;
        for (PHAssetResource *resource in [PHAssetResource assetResourcesForAsset:asset]) {
            if (resource.type != PHAssetResourceTypePhoto && resource.type != PHAssetResourceTypeVideo &&
                resource.type != PHAssetResourceTypePairedVideo && resource.type != PHAssetResourceTypeAlternatePhoto) continue;
            NSString *name = resource.originalFilename.lastPathComponent;
            if (!name.length) continue;
            found = YES;
            NSString *path = [source[@"name"] stringByAppendingPathComponent:name];
            NSString *version = [NSString stringWithFormat:@"%@:%@:%.17g:%ld:%lu:%@", source[@"id"], asset.localIdentifier,
                (asset.modificationDate ?: asset.creationDate).timeIntervalSinceReferenceDate, (long)resource.type, (unsigned long)index++, name];
            [items addObject:@{@"name": name, @"path": path, @"version": version, @"resource": resource}];
        }
        if (!found) [warnings addObject:[NSString stringWithFormat:@"Some originals in %@ were unavailable.", source[@"name"]]];
    }
}

- (void)scan:(void (^)(NSArray<NSDictionary *> *, NSString *))done {
    NSArray *entries = self.entries;
    BOOL native = [NSUserDefaults.standardUserDefaults boolForKey:[@"v2.native." stringByAppendingString:self.account]];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSMutableArray *items = [NSMutableArray array];
        NSMutableOrderedSet *warnings = [NSMutableOrderedSet orderedSet];
        for (NSDictionary *source in entries) {
            if (source[@"album"]) { if (!native) ScanAlbum(source, items, warnings); }
            else ScanFolder(source, items, warnings);
        }
        NSString *warning = [warnings.array componentsJoinedByString:@"\n"];
        dispatch_async(dispatch_get_main_queue(), ^{ done(items.copy, warning); });
    });
}

@end
