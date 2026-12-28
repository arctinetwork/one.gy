#import "Sources.h"
#import "Backup.h"
#import <WebKit/WebKit.h>
#import <Photos/Photos.h>
#import <CommonCrypto/CommonDigest.h>

static NSString *digest(NSString *s) {
    NSData *bytes = [s dataUsingEncoding:NSUTF8StringEncoding];
    unsigned char h[32]; CC_SHA256(bytes.bytes,(CC_LONG)bytes.length,h);
    NSMutableString *key = [NSMutableString string];
    for (int i=0;i<32;i++) [key appendFormat:@"%02x",h[i]];
    return key;
}

@interface Home : UIViewController <WKNavigationDelegate> {
    WKWebView *web;
    UILabel *status;
    UIButton *photos;
    Sources *sources;
    NSString *script, *warning;
    NSArray *queue;
    NSUInteger cursor, failed, uploaded;
    BOOL busy;
    NSUserDefaults *prefs;
}
@end
@implementation Home
- (void)viewDidLoad {
    [super viewDidLoad];
    self.title=@"ONE.GY";
    self.view.backgroundColor=UIColor.systemBackgroundColor;
    prefs=NSUserDefaults.standardUserDefaults;
    sources=[Sources new];
    __weak Home *weak=self;
    sources.changed=^{ [weak sync]; };
    script=[NSString stringWithContentsOfURL:[NSBundle.mainBundle URLForResource:@"Backup" withExtension:@"js"] encoding:NSUTF8StringEncoding error:nil];
    web=[[WKWebView alloc] initWithFrame:CGRectZero configuration:[WKWebViewConfiguration new]];
    web.navigationDelegate=self;
    web.allowsBackForwardNavigationGestures=YES;
    status=[UILabel new]; status.numberOfLines=2; status.font=[UIFont preferredFontForTextStyle:UIFontTextStyleFootnote];
    status.textAlignment=NSTextAlignmentCenter; status.text=@"Sign in and unlock Files to start backup";
    photos=[UIButton buttonWithType:UIButtonTypeSystem];
    photos.titleLabel.numberOfLines=2;
    photos.titleLabel.textAlignment=NSTextAlignmentCenter;
    [photos.heightAnchor constraintGreaterThanOrEqualToConstant:44].active=YES;
    [photos addTarget:self action:@selector(photoMenu) forControlEvents:UIControlEventTouchUpInside];
    [self refreshPhotos];
    [NSTimer scheduledTimerWithTimeInterval:2 target:self selector:@selector(refreshPhotos) userInfo:nil repeats:YES];
    UIStackView *stack=[[UIStackView alloc] initWithArrangedSubviews:@[web,status,photos]];
    stack.axis=UILayoutConstraintAxisVertical; stack.spacing=6; stack.translatesAutoresizingMaskIntoConstraints=NO;
    [self.view addSubview:stack];
    UILayoutGuide *g=self.view.safeAreaLayoutGuide;
    [NSLayoutConstraint activateConstraints:@[[stack.topAnchor constraintEqualToAnchor:g.topAnchor],[stack.bottomAnchor constraintEqualToAnchor:g.bottomAnchor constant:-5],[stack.leftAnchor constraintEqualToAnchor:g.leftAnchor],[stack.rightAnchor constraintEqualToAnchor:g.rightAnchor],[status.heightAnchor constraintGreaterThanOrEqualToConstant:32]]];
    self.navigationItem.leftBarButtonItem=[[UIBarButtonItem alloc] initWithTitle:@"Files" style:UIBarButtonItemStylePlain target:self action:@selector(files)];
    self.navigationItem.rightBarButtonItem=[[UIBarButtonItem alloc] initWithTitle:@"Backup" style:UIBarButtonItemStyleDone target:self action:@selector(menu)];
    if(UIApplication.sharedApplication.applicationState!=UIApplicationStateBackground) [self files];
    else [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(loadIfNeeded) name:UIApplicationDidBecomeActiveNotification object:nil];
    [NSTimer scheduledTimerWithTimeInterval:60 target:self selector:@selector(sync) userInfo:nil repeats:YES];
    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(sync) name:UIApplicationDidBecomeActiveNotification object:nil];
}
- (void)files { if(!busy) [web loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:@"https://one.gy/files"]]]; }
- (void)webView:(WKWebView *)w decidePolicyForNavigationAction:(WKNavigationAction *)action decisionHandler:(void (^)(WKNavigationActionPolicy))reply {
    NSURL *u=action.request.URL;
    BOOL allowed=[u.scheme isEqual:@"https"] && [u.host isEqual:@"one.gy"] && (!u.port || u.port.integerValue==443);
    reply(allowed ? WKNavigationActionPolicyAllow : WKNavigationActionPolicyCancel);
}
- (void)webView:(WKWebView *)w didFinishNavigation:(WKNavigation *)nav { [self performSelector:@selector(sync) withObject:nil afterDelay:1]; }
- (void)webView:(WKWebView *)w didFailProvisionalNavigation:(WKNavigation *)n withError:(NSError *)e { status.text=@"Could not connect. Tap Files to retry."; }
- (void)webViewWebContentProcessDidTerminate:(WKWebView *)w { [w reload]; }
- (void)run:(NSString *)code args:(NSDictionary *)args then:(void (^)(id,NSError *))done {
    [web callAsyncJavaScript:code arguments:args inFrame:nil inContentWorld:WKContentWorld.pageWorld completionHandler:done];
}
- (void)loadIfNeeded { if(!web.URL) [self files]; }
- (void)refreshPhotos {
    BackupController *backup=BackupController.shared;
    NSString *label=backup.connected ? backup.summary : [@"Photos · " stringByAppendingString:backup.summary];
    [photos setTitle:label forState:UIControlStateNormal];
}
- (void)photoMenu {
    BackupController *backup=BackupController.shared;
    if(backup.connected) [backup settings:self];
    else [self menu];
}
- (void)setupPhotos {
    busy=YES;
    [self run:script args:@{@"job":@{@"account":sources.account,@"enroll":@YES}} then:^(NSDictionary *info,NSError *error){
        self->busy=NO;
        if(error || !info){self->status.text=@"Unlock Files to authorize photo backups";return;}
        [BackupController.shared setup:self info:info];
    }];
}
- (void)menu { [self check:YES]; }
- (void)sync { [self check:NO]; }
- (void)check:(BOOL)menu {
    if(busy || self.presentedViewController || UIApplication.sharedApplication.applicationState!=UIApplicationStateActive) return;
    if(![web.URL.path hasPrefix:@"/files"]) { status.text=@"Sign in, then tap Files to enable backup"; return; }
    busy=YES;
    [self run:script args:@{@"job":@{@"check":@YES}} then:^(NSString *account,NSError *error){
        if(error || !account.length){ self->busy=NO; self->status.text=@"Open Files and unlock your encryption keys"; return; }
        self->sources.account=account;
        if(menu){self->busy=NO; [self showMenu]; return;}
        self->status.text=@"Checking selected folders and albums…";
        [self->sources scan:^(NSArray *items,NSString *note){
            self->queue=items; self->warning=note; self->cursor=self->failed=self->uploaded=0;
            [self next];
        }];
    }];
}
- (void)showMenu {
    UIAlertController *a=[UIAlertController alertControllerWithTitle:@"iPhone Backup" message:@"Background Photos uses the native encrypted queue. Files folders and legacy albums require this screen and have a 100 MiB limit per file." preferredStyle:UIAlertControllerStyleActionSheet];
    if(BackupController.shared.connected) [a addAction:[UIAlertAction actionWithTitle:@"Background Photos" style:0 handler:^(id x){[self photoMenu];}]];
    else [a addAction:[UIAlertAction actionWithTitle:@"Enable Background Photos" style:0 handler:^(id x){[self setupPhotos];}]];
    [a addAction:[UIAlertAction actionWithTitle:@"Add Files folder" style:0 handler:^(id x){[self->sources chooseFolder:self];}]];
    if(![prefs boolForKey:[@"v2.native." stringByAppendingString:sources.account]]) [a addAction:[UIAlertAction actionWithTitle:@"Add legacy Photos album" style:0 handler:^(id x){[self->sources chooseAlbum:self];}]];
    [a addAction:[UIAlertAction actionWithTitle:@"Manage selections" style:0 handler:^(id x){[self->sources manage:self];}]];
    [a addAction:[UIAlertAction actionWithTitle:@"Back up now" style:0 handler:^(id x){[self performSelector:@selector(sync) withObject:nil afterDelay:0.5];}]];
    [a addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    a.popoverPresentationController.barButtonItem=self.navigationItem.rightBarButtonItem;
    [self presentViewController:a animated:YES completion:nil];
}
- (void)next {
    if(UIApplication.sharedApplication.applicationState!=UIApplicationStateActive){ busy=NO; queue=nil; status.text=@"Paused until active"; return; }
    while(cursor<queue.count){
        NSDictionary *item=queue[cursor++];
        NSString *key=digest([sources.account stringByAppendingString:item[@"version"]]);
        if([prefs boolForKey:key]) continue;
        status.text=[NSString stringWithFormat:@"Backing up %lu of %lu · %@",(unsigned long)cursor,(unsigned long)queue.count,item[@"name"]];
        [self read:item key:key]; return;
    }
    busy=NO;
    NSString *summary=queue.count ? [NSString stringWithFormat:@"%lu checked · %lu uploaded · %lu failed",(unsigned long)cursor,(unsigned long)uploaded,(unsigned long)failed] : @"Tap Backup to select folders or albums";
    status.text=warning.length ? [summary stringByAppendingFormat:@"\n%@",warning] : summary;
    queue=nil;
}
- (void)skip:(NSString *)reason { failed++; warning=reason; [self next]; }
- (void)read:(NSDictionary *)item key:(NSString *)key {
    const NSUInteger cap=100*1024*1024;
    void (^finish)(NSData *)=^(NSData *data){
        dispatch_async(dispatch_get_main_queue(),^{
            if(!data || data.length>cap){ [self skip:@"Unreadable or over 100 MiB"]; return; }
            NSString *token=[@"pending." stringByAppendingString:key];
            NSString *uid=[self->prefs stringForKey:token] ?: NSUUID.UUID.UUIDString.lowercaseString;
            [self->prefs setObject:uid forKey:token];
            NSDictionary *job=@{@"account":self->sources.account,@"uid":uid,@"size":@(data.length),@"path":item[@"path"],@"name":item[@"name"]};
            [self send:data offset:0 job:job key:key];
        });
    };
    if(item[@"resource"]){
        NSMutableData *bytes=[NSMutableData data];
        PHAssetResourceRequestOptions *opts=[PHAssetResourceRequestOptions new]; opts.networkAccessAllowed=YES;
        [PHAssetResourceManager.defaultManager requestDataForAssetResource:item[@"resource"] options:opts dataReceivedHandler:^(NSData *d){
            if(bytes.length<=cap) [bytes appendData:d];
        } completionHandler:^(NSError *e){finish(e ? nil : bytes);}];
    } else dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0),^{
        NSURL *root=item[@"root"]; BOOL scope=[root startAccessingSecurityScopedResource];
        __block NSData *data=nil;
        [[[NSFileCoordinator alloc] initWithFilePresenter:nil] coordinateReadingItemAtURL:item[@"url"] options:0 error:nil byAccessor:^(NSURL *url){
            NSNumber *size=nil; if([url getResourceValue:&size forKey:NSURLFileSizeKey error:nil] && size.unsignedLongLongValue<=cap) data=[NSData dataWithContentsOfURL:url];
        }];
        if(scope) [root stopAccessingSecurityScopedResource]; finish(data);
    });
}
- (void)send:(NSData *)data offset:(NSUInteger)offset job:(NSDictionary *)job key:(NSString *)key {
    NSUInteger len=MIN(512*1024,data.length-offset);
    NSString *b64=[[data subdataWithRange:NSMakeRange(offset,len)] base64EncodedStringWithOptions:0];
    [self run:@"if(location.origin!=='https://one.gy'||!location.pathname.startsWith('/files'))throw Error(); if(first)window.oneBackupParts={uid,data:[]};const p=window.oneBackupParts;if(p.uid!==uid)throw Error();p.data.push(Uint8Array.from(atob(chunk),c=>c.charCodeAt(0)));return true" args:@{@"chunk":b64,@"first":@(offset==0),@"uid":job[@"uid"]} then:^(id ok,NSError *e){
        if(e){[self skip:@"Transfer interrupted"];return;}
        if(offset+len<data.length){[self send:data offset:offset+len job:job key:key];return;}
        [self run:self->script args:@{@"job":job} then:^(id receipt,NSError *err){
            if(err || !receipt){ [self skip:err.userInfo[@"WKJavaScriptExceptionMessage"] ?: @"Upload failed; will retry"]; return; }
            [self->prefs setBool:YES forKey:key]; [self->prefs removeObjectForKey:[@"pending." stringByAppendingString:key]];
            self->uploaded++; [self next];
        }];
    }];
}
@end
@interface App : UIResponder <UIApplicationDelegate>
@property(nonatomic,strong) UIWindow *window;
@end
@implementation App
- (BOOL)application:(UIApplication *)app didFinishLaunchingWithOptions:(NSDictionary *)options {
    [BackupController.shared launch];
    self.window=[[UIWindow alloc] initWithFrame:UIScreen.mainScreen.bounds];
    self.window.rootViewController=[[UINavigationController alloc] initWithRootViewController:[Home new]];
    [self.window makeKeyAndVisible]; return YES;
}
- (void)application:(UIApplication *)app handleEventsForBackgroundURLSession:(NSString *)identifier completionHandler:(void (^)(void))completionHandler {
    [BackupController.shared events:identifier completion:completionHandler];
}
@end
int main(int argc,char **argv){ @autoreleasepool {return UIApplicationMain(argc,argv,nil,NSStringFromClass(App.class));} }
